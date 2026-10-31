"""Run exactly the authorized frozen Pendo pair with the existing paid supervisor."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import zipfile

import prepare_public_contract_pair as prepared
import prepare_worklist_validation as prep
import run_contract_pair as supervisor

ROOT = prep.ROOT
OUTPUT = ROOT / 'runs/spider33_20261026/pendo_public_contract_pair_r1'
APPROVAL = 'call_bb9f3551b6df4c88a35160fb75ba946e'


def validate(output, *, arms, spend_stop_usd):
    if output.resolve() != OUTPUT or tuple(arms) != prepared.ARMS or spend_stop_usd != 3:
        raise ValueError('Only the authorized frozen pair and USD3 observation limit are allowed.')
    manifest = prep.read(output / 'manifest.json')
    if (manifest['task_id'] != prepared.TASK or manifest['arms'] != list(arms)
            or manifest['maximum_requests_total'] != 40 or manifest['max_requests_per_arm'] != 20
            or manifest['automatic_retry'] or manifest['automatic_expansion'] or manifest['grace'] != 0
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')
            or (output / 'paid_execution').exists() or (output / 'trials').exists()):
        raise ValueError('Frozen configuration changed or the one-shot diagnostic already started.')
    for arm in arms:
        if manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json'):
            raise ValueError('Offline proof changed.')
        if manifest['paid_commands_without_credentials'][arm] != prepared.command(output, arm, preflight=False):
            raise ValueError('Prepared command changed.')
    prepared.validate_proofs(output)
    if any(prep.digest(ROOT / name) != sha for name, sha in prep.read(output / 'runtime_lock.json').items()):
        raise ValueError('Frozen product or base harness changed.')


def reconcile(output):
    rows, identities = [], set()
    for arm in prepared.ARMS:
        trial = output / 'trials' / arm
        starts, ends = supervisor.events(trial, 'attempt-starts'), supervisor.events(trial, 'usage-ledger')
        start_ids = {row['attempt_id'] for row in starts}
        end_ids = {row['attempt_id'] for row in ends}
        collision = bool(identities & start_ids)
        identities.update(start_ids)
        rows.append({'arm': arm, 'requests_started': len(starts), 'requests_completed': len(ends),
            'unfinished_attempt_ids': sorted(start_ids - end_ids),
            'unmatched_terminal_ids': sorted(end_ids - start_ids),
            'duplicate_or_cross_arm_ids': collision or len(start_ids) != len(starts) or len(end_ids) != len(ends),
            'http_errors': sum(row.get('http_status') != 200 for row in ends),
            'unknown_usage': sum(not row.get('usage_known') for row in ends),
            'step_limit_exceeded': len(starts) > 20})
    return {'arms': rows, 'requests_started': sum(row['requests_started'] for row in rows),
            'requests_completed': sum(row['requests_completed'] for row in rows),
            'all_started_have_terminal_receipts': all(not row['unfinished_attempt_ids'] for row in rows),
            'scope': 'Includes all failed/interrupted requests; unknown usage is not zero cost.'}


def run(output, approval):
    if approval != APPROVAL:
        raise ValueError('The explicit new one-pair approval is required.')
    validate(output, arms=prepared.ARMS, spend_stop_usd=3)
    prep.write(output / 'launcher_process.json', {'pid': os.getpid(),
        'started_utc': datetime.now(timezone.utc).isoformat(), 'approval_question_id': approval})
    # Preserve the supervisor as well as the already frozen product. No old
    # manifest or original evaluation result is overwritten.
    sources = [Path(__file__), Path(supervisor.__file__)]
    hashes = {path.relative_to(ROOT).as_posix(): prep.digest(path) for path in sources}
    with zipfile.ZipFile(output / 'paid_supervisor_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    with (output / 'paid_authorization.json').open('x', encoding='utf-8') as handle:
        json.dump({'approval_question_id': approval, 'answer': 'Allow this one small paired test.',
            'received_utc': datetime.now(timezone.utc).isoformat(), 'task_id': prepared.TASK,
            'arms': list(prepared.ARMS), 'shared_requests_per_arm': 20, 'maximum_requests_total': 40,
            'observed_spend_stop_usd': 3, 'original_usd20_grant_reset': False,
            'automatic_retry': False, 'automatic_expansion': False,
            'run_order': list(prepared.ARMS), 'supervisor_runtime_hashes': hashes,
            'supervisor_runtime_zip_sha256': prep.digest(output / 'paid_supervisor_runtime.zip')}, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    supervisor.ARMS = prepared.ARMS
    supervisor.validate = validate
    supervisor.command = lambda directory, arm, preflight=False: prepared.command(directory, arm, preflight=preflight)
    failure = None
    try:
        supervisor.run(output, arms=prepared.ARMS, spend_stop_usd=3)
    except Exception as error:
        failure = type(error).__name__
    finally:
        report = reconcile(output)
        report.update(finished_utc=datetime.now(timezone.utc).isoformat(), failure_type=failure,
            automatic_retry=False, automatic_expansion=False,
            supervisor_unchanged=all(prep.digest(ROOT / name) == sha for name, sha in hashes.items()),
            whole_cohort_accuracy_updated=False)
        prep.write(output / 'terminal_accounting_audit.json', report)
        print(json.dumps(report), flush=True)
    return 1 if failure else 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--approval-question-id', required=True)
    args = parser.parse_args()
    raise SystemExit(run(OUTPUT, args.approval_question_id))
