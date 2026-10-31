"""Trace unresolved reference-only mismatches without model or solver access."""

import argparse
import asyncio
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from check_full300_oracle import check_one, configure_official, database_names, digest, load_tasks
from runtime_common import append, now, read, write


KIND = 'official_comparator_rejected_reference_cause_unresolved'


def selected_tasks(report):
    if not report.get('complete') or report.get('completed_cases') != 300:
        raise ValueError('A completed fixed300 reference self-check is required')
    tasks = [r['task_id'] for r in report['failures'] if any(p['kind'] == KIND for p in r['phases'])]
    if len(tasks) != len(set(tasks)):
        raise ValueError('Duplicate diagnostic tasks')
    return tasks


def result_shape(value, normalize):
    if value is None:
        return {'kind': 'none', 'row_count': 0}
    if not isinstance(value, list):
        return {'kind': type(value).__name__, 'row_count': None}
    normalized = normalize(value)
    rows = [json.dumps(row, sort_keys=True, default=str) for row in normalized]
    return {'kind': 'rows', 'row_count': len(value),
            'ordered_sha256': hashlib.sha256(json.dumps(rows).encode()).hexdigest(),
            'set_sha256': hashlib.sha256(json.dumps(sorted(set(rows))).encode()).hexdigest()}


def install_trace(db, utils, folder):
    phase = {'number': None}
    calls = []

    def log(value):
        value = {'phase': phase['number'], **value}
        calls.append(value)
        append(folder / 'trace.jsonl', value)

    original_execute = utils.execute_queries

    @wraps(original_execute)
    def execute(queries, db_name, conn=None):
        result = original_execute(queries, db_name, conn)
        rows, error, timeout, description = result
        try:
            shape = result_shape(rows, utils.preprocess_results)
        except Exception as exception:
            shape = {'diagnostic_shape_error': type(exception).__name__}
        log({'event': 'execute', 'sql_sha256': hashlib.sha256(json.dumps(queries).encode()).hexdigest(),
             'database': db_name, 'error': error, 'timeout': timeout,
             'column_count': len(description) if description else None, 'result': shape})
        return result

    original_compare = utils.ex_base

    @wraps(original_compare)
    def compare(*args, **kwargs):
        start = len(calls)
        try:
            verdict = original_compare(*args, **kwargs)
        except Exception as exception:
            log({'event': 'compare_exception', 'type': type(exception).__name__, 'message': str(exception)})
            raise
        executions = [r for r in calls[start:] if r['event'] == 'execute']
        log({'event': 'compare', 'verdict': verdict, 'executions': executions,
             'conditions': args[4] if len(args) > 4 else kwargs.get('conditions')})
        return verdict

    original_submit = db._submit_sql_sync

    @wraps(original_submit)
    def submit(*args, **kwargs):
        phase['number'] = args[2].get('_current_phase', 1)
        previous_trace = sys.gettrace()
        exception_count = 0

        def exceptions(frame, event, argument):
            nonlocal exception_count
            if event == 'exception' and exception_count < 64 and (
                    frame.f_code.co_filename == '<string>' or
                    frame.f_code.co_name in {'test_case_default', 'ex_base'}):
                cls, exception, _ = argument
                if cls not in {StopIteration, GeneratorExit}:
                    exception_count += 1
                    log({'event': 'scorer_exception', 'function': frame.f_code.co_name,
                         'filename': frame.f_code.co_filename, 'line': frame.f_lineno,
                         'type': cls.__name__, 'message': str(exception)})
            return exceptions

        sys.settrace(exceptions)
        try:
            response = original_submit(*args, **kwargs)
            log({'event': 'official_verdict', 'response': response.model_dump()})
            return response
        finally:
            sys.settrace(previous_trace)

    utils.execute_queries = db.execute_queries = execute
    utils.ex_base = db.ex_base = compare
    db._submit_sql_sync = submit
    return calls


def explain(events, failed_phase):
    relevant = [r for r in events if r.get('phase') == failed_phase]
    compares = [r for r in relevant if r['event'] == 'compare' and r['verdict'] == 0]
    reasons = []
    for comparison in compares:
        executions = comparison['executions']
        if len(executions) == 2:
            left, right = executions
            if not any(r.get('error') or r.get('timeout') for r in executions):
                if left['result'].get('row_count') == right['result'].get('row_count') == 0:
                    reasons.append('official_comparator_rejects_two_empty_results' if
                        all(r['result'].get('kind') == 'rows' for r in executions) else
                        'official_comparator_rejects_no_row_result')
                elif (all(r['result'].get('kind') == 'rows' for r in executions) and
                        left['result'].get('ordered_sha256') == right['result'].get('ordered_sha256')):
                    reasons.append('same_nonempty_normalized_result_rejected_unresolved')
                elif left['result'].get('set_sha256') == right['result'].get('set_sha256'):
                    reasons.append('equal_row_sets_but_order_differs')
                else:
                    reasons.append('successive_reference_results_differ')
        if any(r.get('error') or r.get('timeout') for r in executions):
            reasons.append('execution_error_inside_comparator')
    exceptions = [r for r in relevant if r['event'] in {'scorer_exception', 'compare_exception'}]
    if exceptions and any(r.get('type') != 'AssertionError' for r in exceptions):
        reasons.append('non_assertion_scorer_exception')
    if not reasons and exceptions:
        reasons.append('custom_assertion_or_other_unresolved_reference_rejection')
    return {'observed_reasons': sorted(set(reasons)), 'exceptions': exceptions,
            'comparison_failures': compares, 'inference_not_a_score_change': True}


def local(value):
    value = str(value).replace('\\', '/')
    return '/mnt/' + value[0].lower() + value[2:] if len(value) > 1 and value[1] == ':' else value


def run(args):
    output, adk = args.output.resolve(), args.adk.resolve()
    config = read(args.run / 'runtime.json')
    config['scoring_data'] = local(config['scoring_data'])
    rows = load_tasks(config)
    report = read(args.report)
    tasks = selected_tasks(report)
    by_id = {r['instance_id']: (i, r) for i, r in enumerate(rows)}
    if any(task not in by_id for task in tasks):
        raise ValueError('Diagnostic task is outside the frozen manifest')
    namespace = 'tr' + hashlib.sha256(str(output).encode()).hexdigest()[:10]
    if args.task:
        if args.task not in tasks:
            raise ValueError('Only previously unresolved reference failures are eligible')
        index, row = by_id[args.task]
        configure_official(adk, output)
        if args.cleanup:
            from shared.db_utils import drop_task_db
            _, database, snapshot = database_names(row, namespace, index)
            drop_task_db(snapshot)
            drop_task_db(database)
            return
        folder = output / row['instance_id']
        from db_environment import server as db
        from shared import db_utils
        trace = install_trace(db, db_utils, folder)
        record = asyncio.run(check_one(row, namespace, index, folder))
        expected = next(r for r in report['failures'] if r['task_id'] == args.task)
        phase = next(p['phase'] for p in expected['phases'] if p['kind'] == KIND)
        write(folder / 'diagnosis.json', {'task_id': args.task, 'failed_phase_from_prior_check': phase,
              'real_model_calls': 0, 'task_namespace': namespace,
              'expected_phase_reached': len(record['submissions']) >= phase,
              'reference_failed_again': len(record['submissions']) >= phase and not record['submissions'][phase - 1]['passed'],
              'error_type': (record.get('error') or {}).get('type'),
              'cleanup_error': (record.get('cleanup_error') or {}).get('type'),
              'explanation': explain(trace, phase)})
        return
    if (output / 'plan.json').exists():
        raise ValueError('Fresh trace required, no automatic restarts')
    output.mkdir(parents=True, exist_ok=True)
    write(output / 'plan.json', {'time_utc': now(), 'pid': os.getpid(), 'task_ids': tasks,
          'real_model_calls': 0, 'source_report_sha256': digest(args.report),
          'scoring_data_sha256': digest(config['scoring_data']), 'source_sha256': digest(__file__),
          'oracle_engine_sha256': digest(Path(__file__).with_name('check_full300_oracle.py')),
          'case_timeout_seconds': 240, 'namespace': namespace,
          'formal_records_changed': False, 'instrumentation': 'Passthrough execution/comparator wrappers and Python exception tracing in diagnostic children only.'})
    records = []
    for task in tasks:
        folder = output / task
        folder.mkdir()
        command = [sys.executable, '-u', str(Path(__file__).resolve()), '--run', str(args.run.resolve()),
                   '--report', str(args.report.resolve()), '--output', str(output), '--adk', str(adk), '--task', task]
        write(output / 'progress.json', {'state': 'running', 'active_task': task, 'completed': len(records),
                                        'expected': len(tasks), 'real_model_calls': 0, 'time_utc': now()})
        with (folder / 'worker.log').open('ab') as log:
            try:
                subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=240, check=True)
                result = read(folder / 'diagnosis.json')
            except Exception as error:
                result = {'task_id': task, 'error_type': type(error).__name__, 'real_model_calls': 0}
                try:
                    subprocess.run(command + ['--cleanup'], stdout=log, stderr=subprocess.STDOUT, timeout=90, check=True)
                except Exception as cleanup_error:
                    result['cleanup_error'] = type(cleanup_error).__name__
        records.append(result)
        append(output / 'diagnoses.jsonl', result)
        print(json.dumps({'task_id': task, 'reasons': result.get('explanation', {}).get('observed_reasons'),
                          'error': result.get('error_type')}), flush=True)
        if result.get('error_type') or result.get('cleanup_error') or (output / 'model_call_denied.jsonl').exists():
            break
    state = 'finished' if len(records) == len(tasks) else 'stopped_for_inspection'
    from collections import Counter
    counts = Counter(reason for r in records for reason in r.get('explanation', {}).get('observed_reasons', []))
    write(output / 'report.json', {'state': state, 'time_utc': now(), 'real_model_calls': 0,
          'completed': len(records), 'expected': len(tasks), 'reason_counts_nonexclusive': dict(counts),
          'errors': sum(bool(r.get('error_type')) for r in records), 'records': records,
          'formal_records_changed': False, 'reasons_may_overlap': True})
    write(output / 'progress.json', {'state': state, 'completed': len(records), 'expected': len(tasks),
                                    'real_model_calls': 0, 'time_utc': now()})


def launch(args):
    if os.name != 'nt':
        raise ValueError('Windows launcher required')
    output = args.output.resolve()
    if output.exists():
        raise ValueError('Fresh trace output required')
    output.mkdir(parents=True)
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
                                     'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    command = ['wsl.exe', '-d', 'Ubuntu-24.04', '--', python, '-u', local(Path(__file__).resolve()),
               '--run', local(args.run.resolve()), '--report', local(args.report.resolve()),
               '--output', local(output), '--adk', local(args.adk.resolve())]
    with (output / 'worker.log').open('ab') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    write(output / 'launcher.json', {'pid': process.pid, 'command': command, 'real_model_calls': 0})
    print(json.dumps({'pid': process.pid, 'real_model_calls': 0, 'output': str(output)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('run', 'report', 'output', 'adk'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--task')
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--launch', action='store_true')
    arguments = parser.parse_args()
    launch(arguments) if arguments.launch else run(arguments)
