"""Replay potentially affected closed SQL trajectories, never regenerate answers."""

import argparse
import ast
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from sqlglot.dialects import Dialect

from check_full300_oracle import configure_official, database_names, digest, load_tasks
from oracle_scorer_compat import install, remove_plain_distinct
from report_comparison import read_jsonl_snapshot, summarize
from runtime_common import append, now, read, write
from trace_oracle_mismatches import local


def normalizers(adk):
    tree = ast.parse((adk / 'shared/db_utils.py').read_text(encoding='utf-8'))
    names = {'remove_comments', 'remove_distinct', '_remove_round_functions', 'remove_round'}
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(nodes) != len(names):
        raise ValueError('Expected official normalizers')
    scope = {'List': list, 're': re}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<official-normalizers>', 'exec'), scope)
    return scope


def normalization_changes(sqls, functions):
    sqls = [sqls] if isinstance(sqls, str) else sqls
    before = functions['remove_round'](functions['remove_distinct'](functions['remove_comments'](sqls)))
    after = functions['remove_round'](remove_plain_distinct(functions['remove_comments'](sqls)))
    try:
        signature = lambda sql: [(t.token_type.name, t.text) for t in Dialect.get_or_raise('postgres').tokenize(sql)]
        return [signature(sql) for sql in before] != [signature(sql) for sql in after]
    except Exception:
        return True


def select_history(entries, task_ids, rows_by_id, functions):
    summarize(entries, task_ids)
    selected = {}
    for entry in entries:
        key = entry['arm'], entry['task_id']
        if key not in selected or selected[key]['record'].get('error_class') in {'infra_failure', 'cleanup_failure'}:
            selected[key] = entry
    checks, unaffected = [], []
    for key, entry in selected.items():
        record = entry['record']
        if record.get('error_class') in {'infra_failure', 'cleanup_failure'}:
            continue
        row = rows_by_id[entry['task_id']]
        actions = [a for a in record.get('actions', []) if a['action'] in {'execute_sql', 'submit_sql'}]
        submissions = [a for a in actions if a['action'] == 'submit_sql']
        if not submissions:
            unaffected.append({'arm': key[0], 'task_id': key[1], 'reason': 'no_submission'})
            continue
        management = any((row if a['phase'] == 1 else row['follow_up']).get('category', 'Query') != 'Query'
                         for a in submissions)
        changed = any(normalization_changes(a['arguments']['sql'], functions) or
                      normalization_changes((row if a['phase'] == 1 else row['follow_up'])['sol_sql'], functions)
                      for a in submissions)
        if management or changed:
            checks.append({'arm': key[0], 'task_id': key[1], 'source_attempt': entry['attempt'],
                           'reason': 'management_connection_or_custom_test' if management else 'normalizer_token_change',
                           'actions': actions})
        else:
            unaffected.append({'arm': key[0], 'task_id': key[1], 'reason': 'identical_normalizer_tokens_query_only'})
    return checks, unaffected


def same_feedback(old, new):
    fields = ('passed', 'reward', 'message', 'phase_completed', 'has_follow_up', 'follow_up_query')
    return all(old.get(key) == new.get(key) for key in fields)


async def replay(check, row, namespace, index, folder):
    from db_environment import server as db
    from shared import db_utils
    from shared.models import InitTaskRequest, ExecuteSQLRequest, SubmitSQLRequest
    task, database, snapshot = database_names(row, namespace, index)
    install(db, db_utils)
    result = {'arm': check['arm'], 'task_id': check['task_id'], 'real_model_calls': 0,
              'actions': [], 'all_submit_feedback_identical': True}
    try:
        await db.init_task(InitTaskRequest(task_id=task, task_data={**row, '_interact_mode': 'a-interact'}))
        for action in check['actions']:
            if db._task_data[task].get('_current_phase', 1) != action['phase']:
                raise ValueError('Replay phase differs from original trajectory')
            if action['action'] == 'execute_sql':
                await db.execute_sql_endpoint(ExecuteSQLRequest(task_id=task, sql=action['arguments']['sql']))
                continue
            response = await db.submit_sql_endpoint(SubmitSQLRequest(task_id=task, sql=action['arguments']['sql']))
            new = response.model_dump()
            identical = same_feedback(action['response'], new)
            result['actions'].append({'phase': action['phase'], 'old_response': action['response'],
                                      'new_response': new, 'identical': identical,
                                      'sql_sha256': hashlib.sha256(action['arguments']['sql'].encode()).hexdigest()})
            if not identical:
                result['all_submit_feedback_identical'] = False
                break
    except Exception as error:
        result['error'] = {'type': type(error).__name__, 'message': str(error)}
        result['all_submit_feedback_identical'] = False
    finally:
        try:
            db_utils.drop_task_db(snapshot)
            db_utils.drop_task_db(database)
        except Exception as error:
            result['cleanup_error'] = type(error).__name__
        write(folder / 'record.json', result)
    return result


def run(args):
    output, adk = args.output.resolve(), args.adk.resolve()
    config = read(args.run / 'runtime.json')
    config['scoring_data'] = local(config['scoring_data'])
    rows = {row['instance_id']: row for row in load_tasks(config)}
    namespace = 'hi' + hashlib.sha256(str(output).encode()).hexdigest()[:10]
    if args.index is not None:
        check = read(output / 'checks.json')[args.index]
        configure_official(adk, output)
        if args.cleanup:
            from shared.db_utils import drop_task_db
            _, database, snapshot = database_names(rows[check['task_id']], namespace, args.index)
            drop_task_db(snapshot)
            drop_task_db(database)
        else:
            asyncio.run(replay(check, rows[check['task_id']], namespace, args.index,
                               output / f'case-{args.index:03}'))
        return
    if (output / 'plan.json').exists():
        raise ValueError('Fresh history audit required')
    gate = read(args.gate)
    if (not gate['eligible_for_historical_submission_audit'] or
            gate['compat_source_sha256'] != digest(Path(__file__).with_name('oracle_scorer_compat.py'))):
        raise ValueError('Full reference non-regression gate required')
    raw = (args.run / 'records.jsonl').read_bytes()
    entries, partial = read_jsonl_snapshot(raw)
    if partial:
        raise ValueError('Incomplete journal read, do not audit an unstable snapshot')
    checks, unaffected = select_history(entries, config['task_ids'], rows, normalizers(adk))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'records.snapshot.jsonl').write_bytes(raw)
    write(output / 'checks.json', checks)
    write(output / 'plan.json', {'time_utc': now(), 'pid': os.getpid(), 'namespace': namespace,
          'real_model_calls': 0, 'scoring_data_sha256': digest(config['scoring_data']),
          'formal_journal_sha256': hashlib.sha256(raw).hexdigest(), 'source_sha256': digest(__file__),
          'compat_source_sha256': gate['compat_source_sha256'], 'checks': len(checks),
          'unaffected': unaffected, 'formal_records_changed': False})
    results = []
    for index, check in enumerate(checks):
        folder = output / f'case-{index:03}'
        folder.mkdir()
        write(output / 'progress.json', {'state': 'running', 'completed': len(results), 'expected': len(checks),
                                        'active': [check['arm'], check['task_id']], 'real_model_calls': 0})
        command = [sys.executable, '-u', str(Path(__file__).resolve()), '--run', str(args.run.resolve()),
                   '--adk', str(adk), '--gate', str(args.gate.resolve()), '--output', str(output), '--index', str(index)]
        with (folder / 'worker.log').open('ab') as log:
            try:
                subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=240, check=True)
                result = read(folder / 'record.json')
            except Exception as error:
                result = {'arm': check['arm'], 'task_id': check['task_id'], 'error_type': type(error).__name__,
                          'all_submit_feedback_identical': False}
                try:
                    subprocess.run(command + ['--cleanup'], stdout=log, stderr=subprocess.STDOUT, timeout=90, check=True)
                except Exception as cleanup_error:
                    result['cleanup_error'] = type(cleanup_error).__name__
        results.append(result)
        append(output / 'results.jsonl', result)
        print(json.dumps({'arm': check['arm'], 'task': check['task_id'],
                          'feedback_identical': result['all_submit_feedback_identical']}), flush=True)
        if result.get('error') or result.get('error_type') or result.get('cleanup_error'):
            break
    ready = len(results) == len(checks) and all(r['all_submit_feedback_identical'] and not r.get('cleanup_error') for r in results)
    report = {'time_utc': now(), 'real_model_calls': 0, 'completed': len(results), 'expected': len(checks),
              'unchanged_query_or_no_submit_cases': len(unaffected), 'feedback_equivalent_on_snapshot': ready,
              'formal_journal_snapshot_sha256': hashlib.sha256(raw).hexdigest(), 'records': results,
              'compat_source_sha256': gate['compat_source_sha256'], 'formal_records_changed': False,
              'deployment_requirement': 'No newly closed unaudited potentially affected trajectories at the drained boundary.'}
    write(output / 'report.json', report)
    write(output / 'progress.json', {'state': 'finished' if len(results) == len(checks) else 'stopped_for_inspection',
                                    'completed': len(results), 'expected': len(checks), 'real_model_calls': 0})


def launch(args):
    if os.name != 'nt' or args.output.exists():
        raise ValueError('Windows and fresh output required')
    args.output.mkdir(parents=True)
    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
                                     'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    command = ['wsl.exe', '-d', 'Ubuntu-24.04', '--', python, '-u', local(Path(__file__).resolve())]
    for name in ('run', 'adk', 'gate', 'output'):
        command += ['--' + name, local(getattr(args, name).resolve())]
    with (args.output / 'worker.log').open('ab') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    write(args.output / 'launcher.json', {'pid': process.pid, 'real_model_calls': 0})
    print(json.dumps({'pid': process.pid, 'real_model_calls': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('run', 'adk', 'gate', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--index', type=int)
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--launch', action='store_true')
    arguments = parser.parse_args()
    launch(arguments) if arguments.launch else run(arguments)
