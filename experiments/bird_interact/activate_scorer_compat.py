"""Gated common scorer maintenance; budgets, sources and valid outcomes stay fixed."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess

import revise_response_transport as transport
from audit_scorer_history import normalizers, select_history
from check_full300_oracle import load_tasks
from probe_recovered_request import live
from report_comparison import read_jsonl_snapshot
from runtime_common import audit, now, read, write


REVISION = 'scorer_compat_r1'
SCORER = 'postgres_operator_connection_r1'
MODULE = 'oracle_scorer_compat.py'


def validate_reference(gate):
    if (gate.get('completed_cases') != 300 or gate.get('model_requests') != 0 or
            not gate.get('eligible_for_historical_submission_audit') or gate.get('phase_losses') or
            gate.get('runtime_or_cleanup_errors')):
        raise ValueError('Completed fixed300 reference non-regression required')
    if transport.digest(Path(__file__).with_name(MODULE)) != gate['compat_source_sha256']:
        raise ValueError('The validated compatibility source has changed')


def covered_history(checks, audited, report):
    if not report.get('feedback_equivalent_on_snapshot') or report.get('real_model_calls') != 0:
        raise ValueError('Identical historical submit feedback required')
    key = lambda check: (check['arm'], check['task_id'], check['source_attempt'])
    covered = {key(check): check for check in audited}
    if any(key(check) not in covered or covered[key(check)] != check for check in checks):
        raise ValueError('Newly closed potentially affected trajectories require a fresh history audit')


def prepare(run, coordinator, gate_path, resume_preparation=False):
    gate = read(gate_path)
    validate_reference(gate)
    transport.REVISION = REVISION
    revision = run / 'runtime_revisions' / REVISION
    if resume_preparation:
        partial = read(revision / 'plan.json')
        if (partial['coordinator_pid'] != coordinator or not live(coordinator) or
                int((run / 'coordinator.lock').read_text()) != coordinator or
                partial.get('wrapper_source_sha256') or (run / 'scorer-maintenance.json').exists() or
                (revision / 'deployment.json').exists()):
            raise ValueError('Only the verified live, incomplete preparation can be resumed')
        transport.validate_hashes(run, read(revision / 'original/runtime_hashes.json'))
        transport.validate_hashes(Path(__file__).parent, partial['replacement_sha256'])
    else:
        transport.prepare(run, coordinator)
    plan = read(revision / 'plan.json')
    plan.update(reason='Correct independently reproduced scorer operator corruption and provided-connection isolation defects',
                reference_gate_path=str(gate_path), reference_gate_sha256=transport.digest(gate_path),
                compat_source_sha256=gate['compat_source_sha256'], scorer_compatibility_revision=SCORER,
                wrapper_source_sha256=transport.digest(Path(__file__)),
                resumed_incomplete_preparation=resume_preparation,
                historical_feedback_gate_required=True, staged_transport_defaults_remain_legacy_until_commit=True)
    write(revision / 'plan.json', plan)
    shutil.copyfile(Path(__file__).with_name(MODULE), revision / MODULE)
    write(run / 'scorer-maintenance.json', {'revision': REVISION, 'time_utc': now(),
          'coordinator_pid': coordinator, 'reason': plan['reason'], 'new_runtime_admissions_disabled': True})
    print(json.dumps({'maintenance_prepared': True, 'coordinator_still_live': live(coordinator), 'model_requests': 0}))


def stage(run):
    transport.REVISION = REVISION
    transport.deploy(run)
    # New service code is installed with no compatibility flag. Maintenance
    # still blocks admission; history can now include imported drained records.
    if read(run / 'runtime.json').get('scorer_compatibility_revision'):
        raise ValueError('Expected legacy scorer until the final history gate')
    print(json.dumps({'staged_legacy_only': True, 'admissions_blocked': True, 'model_requests': 0}))


def commit(run, history, adk):
    revision = run / 'runtime_revisions' / REVISION
    plan, gate = read(revision / 'plan.json'), read(read(revision / 'plan.json')['reference_gate_path'])
    if transport.digest(Path(plan['reference_gate_path'])) != plan['reference_gate_sha256']:
        raise ValueError('Reference gate receipt changed')
    validate_reference(gate)
    if transport.digest(Path(__file__)) != plan['wrapper_source_sha256']:
        raise ValueError('Maintenance implementation changed')
    if (live(plan['coordinator_pid']) or transport.task_processes(run) or
            (run / 'coordinator.lock').exists() or (run / 'dispatch-stop.json').exists()):
        raise ValueError('No live owned task/coordinator, lock or unresolved stop is permitted')
    if read(run / 'scorer-maintenance.json')['revision'] != REVISION:
        raise ValueError('Maintenance marker ownership mismatch')
    if not (revision / 'deployment.json').exists() or (revision / 'scorer_commit.json').exists():
        raise ValueError('One staged, uncommitted maintenance required')
    config = read(run / 'runtime.json')
    transport.validate_hashes(run, read(run / 'runtime_hashes.json'))
    source = Path(config['source_root'])
    transport.validate_hashes(source, read(source / 'freeze_hashes.json'))
    rows = {row['instance_id']: row for row in load_tasks(config)}
    entries, partial = read_jsonl_snapshot((run / 'records.jsonl').read_bytes())
    if partial:
        raise ValueError('Closed history snapshot is incomplete')
    checks, unaffected = select_history(entries, config['task_ids'], rows, normalizers(adk))
    history_report, history_checks = read(history / 'report.json'), read(history / 'checks.json')
    if history_report['compat_source_sha256'] != gate['compat_source_sha256']:
        raise ValueError('History audit tested another implementation')
    covered_history(checks, history_checks, history_report)
    if audit(run / 'trials')['unclosed']:
        raise ValueError('Unclosed model requests prevent activation')
    hashes = read(run / 'runtime_hashes.json')
    target = run / 'runtime' / MODULE
    if target.exists():
        raise ValueError('An unplanned compatibility module already exists')
    if transport.digest(revision / MODULE) != gate['compat_source_sha256']:
        raise ValueError('Staged scorer module changed')
    shutil.copyfile(revision / MODULE, target)
    hashes[str(Path('runtime') / MODULE)] = transport.digest(target)
    write(run / 'runtime_hashes.json', hashes)
    updated = {**config, 'scorer_compatibility_revision': SCORER,
               'scorer_compatibility_sha256': gate['compat_source_sha256']}
    write(run / 'runtime.json', updated)
    write(revision / 'scorer_commit.json', {'time_utc': now(), 'reference_gate_sha256': transport.digest(Path(plan['reference_gate_path'])),
          'history_report_sha256': transport.digest(history / 'report.json'), 'history_checks': len(checks),
          'unaffected_closed_cases': len(unaffected), 'formal_feedback_changed': False,
          'source_algorithms_changed': False, 'model_requests': 0,
          'historical_valid_records_replaced': False, 'spending_or_retry_limits_reset': False,
          'config_before_sha256': transport.digest(revision / 'original/runtime.json'),
          'config_after_sha256': transport.digest(run / 'runtime.json'), 'runtime_hashes': hashes})
    (run / 'scorer-maintenance.json').unlink()
    print(json.dumps({'scorer_committed': SCORER, 'history_checks': len(checks), 'model_requests': 0}))


def launch(run):
    revision = run / 'runtime_revisions' / REVISION
    if ((run / 'scorer-maintenance.json').exists() or (run / 'coordinator.lock').exists()
            or (run / 'dispatch-stop.json').exists() or transport.task_processes(run)
            or (revision / 'launch.json').exists()):
        raise ValueError('One committed, stopped, unlocked admission boundary required')
    receipt = read(revision / 'scorer_commit.json')
    config = read(run / 'runtime.json')
    if (config.get('scorer_compatibility_revision') != SCORER or
            transport.digest(run / 'runtime.json') != receipt['config_after_sha256']):
        raise ValueError('Committed runtime differs from activation receipt')
    transport.validate_hashes(run, read(run / 'runtime_hashes.json'))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(config['repo']) / 'config.local.py'))
    from run_comparison import quota
    balance = quota()
    spent = (config['opening_quota']['available_units'] - balance['available_units']) / 500000
    if spent >= config['observed_stop_usd'] or balance['available_usd'] <= config['reserve_usd']:
        raise ValueError('Original account spend/reserve guard reached; no reset')
    command = [str(Path(config['repo']) / '.venv/Scripts/python.exe'), '-u',
               str(run / 'runtime/run_comparison.py'), '--output', str(run), '--resume']
    with (run / 'coordinator.scorer_compat_r1.stdout.log').open('x', encoding='utf-8') as stdout, \
         (run / 'coordinator.scorer_compat_r1.stderr.log').open('x', encoding='utf-8') as stderr:
        process = subprocess.Popen(command, cwd=config['repo'], stdout=stdout, stderr=stderr,
            env={**os.environ, 'PYTHONUTF8': '1'}, creationflags=subprocess.CREATE_NO_WINDOW)
    write(revision / 'launch.json', {'time_utc': now(), 'pid': process.pid, 'command': command, 'quota': balance,
                                   'account_spending_window_reset': False, 'retry_allowances_reset': False})
    print(json.dumps({'pid': process.pid, 'remaining_usd': balance['available_usd'], 'original_window_spent_usd': spent}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('prepare', 'stage', 'commit', 'launch'))
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--coordinator', type=int)
    parser.add_argument('--gate', type=Path)
    parser.add_argument('--history', type=Path)
    parser.add_argument('--adk', type=Path)
    parser.add_argument('--resume-preparation', action='store_true')
    arguments = parser.parse_args()
    target = arguments.run.resolve()
    if arguments.mode == 'prepare':
        prepare(target, arguments.coordinator, arguments.gate.resolve(), arguments.resume_preparation)
    elif arguments.mode == 'stage':
        stage(target)
    elif arguments.mode == 'commit':
        commit(target, arguments.history.resolve(), arguments.adk.resolve())
    else:
        launch(target)
