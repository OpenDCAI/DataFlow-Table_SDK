"""Zero-model official reference self-check, separate from solver evaluation."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types

from runtime_common import append, now, read, write


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_tasks(config):
    ids = config['task_ids']
    if len(ids) != 300 or len(set(ids)) != 300:
        raise ValueError('Exactly 300 distinct manifest tasks required')
    rows = [json.loads(line) for line in Path(config['scoring_data']).read_text(encoding='utf-8').splitlines() if line.strip()]
    indexed = {row['instance_id']: row for row in rows}
    if len(indexed) != len(rows) or set(indexed) != set(ids):
        raise ValueError('Scoring data must match the manifest exactly')
    return [indexed[task] for task in ids]


def sql_text(value):
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(x, str) and x.strip() for x in value):
        return ';\n'.join(value)
    raise ValueError('Missing or invalid official reference SQL')


def database_names(row, namespace, index):
    task = f'{namespace}_{index:03}'
    base = row['selected_database']
    if not base.replace('_', '').isalnum() or not namespace.replace('_', '').isalnum():
        raise ValueError('Unsafe isolated database identifier')
    name = f'{base}__{task}'
    snapshot = name + '__p1snap'
    if len(snapshot.encode()) > 63:
        raise ValueError('Oracle database identifier would be truncated')
    return task, name, snapshot


def summary(records, total):
    return {'official_reference_selfcheck_only': True, 'agent_evaluation': False,
            'real_model_calls': 0, 'attempts': len(records), 'expected': total,
            'p1_passed': sum(bool(x.get('p1_passed')) for x in records),
            'p2_passed': sum(bool(x.get('p2_passed')) for x in records),
            'both_passed': sum(bool(x.get('p1_passed') and x.get('p2_passed')) for x in records),
            'errors': sum(bool(x.get('error')) for x in records),
            'cleanup_errors': sum(bool(x.get('cleanup_error')) for x in records)}


def configure_official(adk, output):
    # No real credential is read. Deny any accidental model entry point.
    for key in list(os.environ):
        if any(token in key.upper() for token in ('API_KEY', 'AUTH_TOKEN', 'ACCESS_TOKEN')):
            os.environ.pop(key, None)
    os.environ.update(PG_HOST='127.0.0.1', PG_PORT='55432', PG_USER='root', PG_PASSWORD='123123',
                      DATASET='lite', PROMPT_VERSION='v2', BIRD_API_BASE='http://127.0.0.1:1',
                      BIRD_API_KEY='oracle-no-model', OPENAI_API_KEY='oracle-no-model',
                      ANTHROPIC_API_KEY='oracle-no-model')
    sys.path.insert(0, str(adk))
    os.chdir(adk)
    module = types.ModuleType('shared.llm')

    def forbidden(*args, **kwargs):
        append(output / 'model_call_denied.jsonl', {'time_utc': now()})
        raise RuntimeError('Model access is forbidden in the oracle self-check')

    module.call_llm = forbidden
    sys.modules['shared.llm'] = module


async def check_one(row, namespace, index, folder):
    from db_environment import server as db
    from shared.models import InitTaskRequest, SchemaRequest, SubmitSQLRequest
    task, expected_db, expected_snapshot = database_names(row, namespace, index)
    result = {'task_id': row['instance_id'], 'category': row.get('category'), 'oracle_task_id': task,
              'database': expected_db, 'snapshot': expected_snapshot, 'started_utc': now(),
              'official_reference_only': True, 'real_model_calls': 0, 'submissions': []}
    started = time.monotonic()
    try:
        await db.init_task(InitTaskRequest(task_id=task, task_data={**row, '_interact_mode': 'a-interact'}))
        if db._task_data[task]['_task_db'] != expected_db:
            raise ValueError('Unexpected task database; refuse further operations')
        schema = await db.get_schema(SchemaRequest(task_id=task))
        if 'CREATE TABLE' not in schema.get('schema', '') or 'Schema not available' in schema.get('schema', ''):
            raise ValueError('Official schema unavailable')
        for number, phase in enumerate((row, row.get('follow_up') or {}), 1):
            response = await db.submit_sql_endpoint(SubmitSQLRequest(task_id=task, sql=sql_text(phase.get('sol_sql'))))
            value = response.model_dump()
            result['submissions'].append(value)
            result[f'p{number}_passed'] = bool(value.get('passed'))
            if not value.get('passed'):
                break
            if value.get('phase_completed') != number:
                raise ValueError('Unexpected official phase result')
            if number == 1 and not value.get('has_follow_up'):
                raise ValueError('Official follow-up missing')
    except Exception as error:
        result['error'] = {'type': type(error).__name__, 'message': str(error)}
    finally:
        try:
            from shared.db_utils import drop_task_db
            # Only these exact, prevalidated oracle names may be removed.
            drop_task_db(expected_snapshot)
            drop_task_db(expected_db)
        except Exception as error:
            result['cleanup_error'] = {'type': type(error).__name__, 'message': str(error)}
        result.update(finished_utc=now(), seconds=time.monotonic() - started)
        write(folder / 'record.json', result)
    return result


def launch(args):
    if os.name != 'nt':
        raise ValueError('--launch is a Windows-only launcher')
    output = args.output.resolve()
    if output.exists():
        raise ValueError('Fresh oracle output required; never overwrite a check')
    output.mkdir(parents=True)

    def linux(path):
        value = str(Path(path).resolve()).replace('\\', '/')
        return '/mnt/' + value[0].lower() + value[2:]

    python = subprocess.check_output(['wsl.exe', '-d', 'Ubuntu-24.04', '--', 'sh', '-c',
                                     'printf %s "$HOME/.venvs/bird-interact-adk/bin/python"'], text=True).strip()
    command = ['wsl.exe', '-d', 'Ubuntu-24.04', '--', python, '-u', linux(__file__),
               '--run', linux(args.run), '--output', linux(output), '--adk', linux(args.adk),
               '--limit', str(args.limit), '--case-timeout', str(args.case_timeout)]
    with (output / 'worker.log').open('ab') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    write(output / 'launcher.json', {'time_utc': now(), 'launcher_pid': process.pid,
                                    'real_model_calls': 0, 'command': command})
    print(json.dumps({'pid': process.pid, 'output': str(output), 'real_model_calls': 0}))


def run(args):
    if os.name == 'nt':
        raise ValueError('Use --launch; official PostgreSQL tools run inside WSL')
    output, adk = args.output.resolve(), args.adk.resolve()
    output.mkdir(parents=True, exist_ok=True)
    config = read(args.run / 'runtime.json')
    # The saved configuration contains Windows paths, translated only for WSL reads.
    def local(value):
        value = str(value).replace('\\', '/')
        return '/mnt/' + value[0].lower() + value[2:] if len(value) > 1 and value[1] == ':' else value
    config['scoring_data'] = local(config['scoring_data'])
    rows = load_tasks(config)
    if args.limit not in (2, 300):
        raise ValueError('Only a two-case smoke check or the fixed full300 check is supported')
    namespace = 'or' + hashlib.sha256(str(output).encode()).hexdigest()[:10]
    if args.case_index is not None:
        configure_official(adk, output)
        row = rows[args.case_index]
        if args.cleanup:
            from shared.db_utils import drop_task_db
            _, name, snapshot = database_names(row, namespace, args.case_index)
            drop_task_db(snapshot)
            drop_task_db(name)
        else:
            asyncio.run(check_one(row, namespace, args.case_index, output / f'case-{args.case_index:03}'))
        return
    if (output / 'plan.json').exists():
        raise ValueError('A previous oracle plan exists; no implicit restart')
    write(output / 'plan.json', {'time_utc': now(), 'pid': os.getpid(), 'task_ids': [r['instance_id'] for r in rows[:args.limit]],
          'real_model_calls': 0, 'scored_solver_tasks': 0, 'database_namespace': namespace,
          'scoring_data_sha256': digest(config['scoring_data']), 'runtime_config_sha256': digest(args.run / 'runtime.json'),
          'official_sources': {name: digest(adk / name) for name in ('db_environment/server.py', 'shared/db_utils.py', 'shared/models.py')},
          'selfcheck_source_sha256': digest(__file__), 'case_timeout_seconds': args.case_timeout,
          'implementation': 'Same official endpoint functions, in isolated Linux child processes; no simulator or model calls.'})
    records = []
    for index, row in enumerate(rows[:args.limit]):
        folder = output / f'case-{index:03}'
        folder.mkdir()
        command = [sys.executable, '-u', str(Path(__file__).resolve()), '--run', str(args.run.resolve()),
                   '--output', str(output), '--adk', str(adk), '--limit', str(args.limit), '--case-index', str(index)]
        write(output / 'progress.json', {**summary(records, args.limit), 'state': 'running', 'active_task': row['instance_id'], 'time_utc': now()})
        with (folder / 'worker.log').open('ab') as log:
            try:
                process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=args.case_timeout)
                if process.returncode != 0 or not (folder / 'record.json').exists():
                    raise RuntimeError(f'Oracle subprocess exited {process.returncode}; inspect child log')
            except (subprocess.TimeoutExpired, RuntimeError) as error:
                record = {'task_id': row['instance_id'], 'real_model_calls': 0,
                          'error': {'type': type(error).__name__, 'message': str(error)}}
                try:
                    subprocess.run(command + ['--cleanup'], stdout=log, stderr=subprocess.STDOUT, timeout=90, check=True)
                except Exception as cleanup_error:
                    record['cleanup_error'] = {'type': type(cleanup_error).__name__, 'message': str(cleanup_error)}
                write(folder / 'record.json', record)
        record = read(folder / 'record.json')
        records.append(record)
        append(output / 'records.jsonl', record)
        print(json.dumps({'index': index + 1, 'task_id': row['instance_id'],
                          'p1': record.get('p1_passed'), 'p2': record.get('p2_passed'), 'error': record.get('error')}), flush=True)
        if record.get('cleanup_error') or (output / 'model_call_denied.jsonl').exists():
            break
        if len(records) >= 3 and all(x.get('error') for x in records[-3:]):
            break
    state = 'finished' if len(records) == args.limit else 'stopped_for_inspection'
    result = {**summary(records, args.limit), 'state': state, 'time_utc': now(),
              'failures': [r['task_id'] for r in records if not (r.get('p1_passed') and r.get('p2_passed'))]}
    write(output / 'progress.json', result)
    write(output / 'report.json', result)
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--adk', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=300)
    parser.add_argument('--case-timeout', type=int, default=240)
    parser.add_argument('--case-index', type=int)
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--launch', action='store_true')
    arguments = parser.parse_args()
    launch(arguments) if arguments.launch else run(arguments)
