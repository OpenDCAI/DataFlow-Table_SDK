"""Zero-model reference and saved-P1 regrades; never update formal records."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from check_full300_oracle import check_one, configure_official, database_names, digest, load_tasks
from oracle_scorer_compat import install
from report_comparison import read_jsonl_snapshot, summarize
from runtime_common import append, now, read, write
from trace_oracle_mismatches import local, selected_tasks


def saved_p1_candidates(entries, ids):
    summarize(entries, ids)
    selected = {}
    for entry in entries:
        key = entry['arm'], entry['task_id']
        if key not in selected or selected[key]['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}:
            selected[key] = entry
    result = []
    pattern = re.compile(r'\bDISTINCT\s+ON\b|\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b', re.I)
    for (arm, task), entry in selected.items():
        if entry['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}:
            continue
        for index, action in enumerate(entry['record'].get('actions', [])):
            if action['action'] == 'submit_sql' and action['phase'] == 1 and pattern.search(action['arguments'].get('sql', '')):
                result.append({'kind': 'saved_p1_submission', 'arm': arm, 'task_id': task,
                               'source_attempt': entry['attempt'], 'action_index': index,
                               'sql': action['arguments']['sql'], 'original_response': action['response']})
    return result


async def saved_submit(row, check, namespace, index, folder):
    from db_environment import server as db
    from shared.models import InitTaskRequest, SubmitSQLRequest
    from shared.db_utils import drop_task_db
    task, database, snapshot = database_names(row, namespace, index)
    result = {'task_id': row['instance_id'], 'real_model_calls': 0, 'diagnostic_only': True,
              'sql_sha256': hashlib.sha256(check['sql'].encode()).hexdigest()}
    try:
        await db.init_task(InitTaskRequest(task_id=task, task_data={**row, '_interact_mode': 'a-interact'}))
        response = await db.submit_sql_endpoint(SubmitSQLRequest(task_id=task, sql=check['sql']))
        result['response'] = response.model_dump()
    except Exception as error:
        result['error'] = {'type': type(error).__name__, 'message': str(error)}
    finally:
        try:
            drop_task_db(snapshot)
            drop_task_db(database)
        except Exception as error:
            result['cleanup_error'] = type(error).__name__
        write(folder / 'record.json', result)
    return result


def run(args):
    output, adk = args.output.resolve(), args.adk.resolve()
    config = read(args.run / 'runtime.json')
    config['scoring_data'] = local(config['scoring_data'])
    rows = load_tasks(config)
    by_id = {row['instance_id']: row for row in rows}
    namespace = 'co' + hashlib.sha256(str(output).encode()).hexdigest()[:10]
    if args.index is not None:
        check = read(output / 'checks.json')[args.index]
        row = by_id[check['task_id']]
        configure_official(adk, output)
        if args.cleanup:
            from shared.db_utils import drop_task_db
            _, database, snapshot = database_names(row, namespace, args.index)
            drop_task_db(snapshot)
            drop_task_db(database)
            return
        from db_environment import server as db
        from shared import db_utils
        folder = output / f'case-{args.index:03}'
        revision = install(db, db_utils, lambda event: append(folder / 'connection_rebindings.jsonl', event))
        result = asyncio.run(check_one(row, namespace, args.index, folder) if check['kind'] == 'reference'
                             else saved_submit(row, check, namespace, args.index, folder))
        write(folder / 'compatibility.json', revision)
        return
    if (output / 'plan.json').exists():
        raise ValueError('Fresh diagnostic required; no implicit restart')
    raw = (args.run / 'records.jsonl').read_bytes()
    entries, partial = read_jsonl_snapshot(raw)
    if partial:
        raise ValueError('Retry the read, not a model task: incomplete journal tail')
    if args.full_reference_only:
        if not read(args.report).get('complete'):
            raise ValueError('Complete reference baseline required')
        if read(args.baseline / 'plan.json')['scoring_data_sha256'] != digest(config['scoring_data']):
            raise ValueError('Reference baselines must use identical scoring input')
        tasks = config['task_ids']
        checks = [{'kind': 'reference', 'task_id': task,
                   'baseline_record': read(args.baseline / f'case-{i:03}' / 'record.json')}
                  for i, task in enumerate(tasks)]
        if any(check['baseline_record']['task_id'] != check['task_id'] or
               not check['baseline_record'].get('official_reference_only') or
               check['baseline_record'].get('real_model_calls') != 0 for check in checks):
            raise ValueError('Baseline order differs from the fixed300 manifest')
    else:
        tasks = selected_tasks(read(args.report))
        checks = [{'kind': 'reference', 'task_id': task,
                   'baseline_record': read(args.baseline / task / 'record.json')} for task in tasks]
        checks += saved_p1_candidates(entries, config['task_ids'])
    if any(check['task_id'] not in by_id for check in checks):
        raise ValueError('All checks must belong to the fixed manifest')
    output.mkdir(parents=True, exist_ok=True)
    (output / 'formal_records.snapshot.jsonl').write_bytes(raw)
    write(output / 'checks.json', checks)
    write(output / 'plan.json', {'time_utc': now(), 'pid': os.getpid(), 'namespace': namespace,
          'real_model_calls': 0, 'formal_records_changed': False,
          'formal_journal_snapshot_sha256': hashlib.sha256(raw).hexdigest(),
          'source_sha256': digest(__file__), 'compat_source_sha256': digest(Path(__file__).with_name('oracle_scorer_compat.py')),
          'scoring_data_sha256': digest(config['scoring_data']), 'checks': len(checks),
          'reference_checks': len(tasks), 'saved_p1_checks': len(checks) - len(tasks),
          'reference_sql_modified': False, 'empty_result_policy_modified': False,
          'full_reference_only': args.full_reference_only,
          'selection': ('Full fixed300 reference-only regression against the same reference input; no saved model answers.'
                        if args.full_reference_only else
                        'Unresolved independent oracle cases, then first-valid formal P1 submissions containing a potentially damaged operator; no new SQL generation.')})
    records = []
    for index, check in enumerate(checks):
        folder = output / f'case-{index:03}'
        folder.mkdir()
        command = [sys.executable, '-u', str(Path(__file__).resolve()), '--run', str(args.run.resolve()),
                   '--report', str(args.report.resolve()), '--baseline', str(args.baseline.resolve()),
                   '--adk', str(adk), '--output', str(output), '--index', str(index)]
        write(output / 'progress.json', {'state': 'running', 'completed': len(records), 'expected': len(checks),
                                        'active_task': check['task_id'], 'kind': check['kind'], 'real_model_calls': 0})
        with (folder / 'worker.log').open('ab') as log:
            try:
                subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=240, check=True)
                record = read(folder / 'record.json')
            except Exception as error:
                record = {'error': {'type': type(error).__name__, 'message': str(error)}}
                try:
                    subprocess.run(command + ['--cleanup'], stdout=log, stderr=subprocess.STDOUT, timeout=90, check=True)
                except Exception as cleanup_error:
                    record['cleanup_error'] = type(cleanup_error).__name__
        entry = {'kind': check['kind'], 'task_id': check['task_id'], 'record': record,
                 'baseline_record': check.get('baseline_record'), 'arm': check.get('arm'),
                 'original_response': check.get('original_response')}
        records.append(entry)
        append(output / 'records.jsonl', entry)
        print(json.dumps({'kind': check['kind'], 'task': check['task_id'],
              'p1': record.get('p1_passed'), 'p2': record.get('p2_passed'),
              'saved_candidate_passed': record.get('response', {}).get('passed'), 'error': record.get('error')}), flush=True)
        if record.get('error') or record.get('cleanup_error') or (output / 'model_call_denied.jsonl').exists():
            break
    state = 'finished' if len(records) == len(checks) else 'stopped_for_inspection'
    write(output / 'report.json', {'state': state, 'time_utc': now(), 'real_model_calls': 0,
          'completed': len(records), 'expected': len(checks), 'records': records,
          'formal_records_changed': False, 'not_an_agent_accuracy_improvement': True})
    write(output / 'progress.json', {'state': state, 'completed': len(records), 'expected': len(checks), 'real_model_calls': 0})


def launch(args):
    if os.name != 'nt' or args.output.exists():
        raise ValueError('Windows launcher and fresh output required')
    output = args.output.resolve()
    output.mkdir(parents=True)
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
                                     'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    command = ['wsl.exe', '-d', 'Ubuntu-24.04', '--', python, '-u', local(Path(__file__).resolve())]
    for name in ('run', 'report', 'baseline', 'adk', 'output'):
        command.extend(['--' + name, local(getattr(args, name).resolve())])
    if args.full_reference_only:
        command.append('--full-reference-only')
    with (output / 'worker.log').open('ab') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    write(output / 'launcher.json', {'pid': process.pid, 'command': command, 'real_model_calls': 0})
    print(json.dumps({'pid': process.pid, 'real_model_calls': 0, 'output': str(output)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('run', 'report', 'baseline', 'adk', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--index', type=int)
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--launch', action='store_true')
    parser.add_argument('--full-reference-only', action='store_true')
    arguments = parser.parse_args()
    launch(arguments) if arguments.launch else run(arguments)
