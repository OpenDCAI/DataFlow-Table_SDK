"""Run the frozen Synthea pair under renewed standing small-diagnostic permission."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import zipfile

import prepare_public_contract_pair as prepared
import prepare_worklist_validation as prep
import launch_public_contract_pair as previous
import run_contract_pair as supervisor


OUTPUT = prep.ROOT / 'runs/spider33_20261026/synthea_public_contract_pair_r1'
TASK = 'synthea001'
APPROVAL = 'call_ff887a59b7a0451f8cba51bbf733ea15'


def validate(output, *, arms, spend_stop_usd):
    if output.resolve() != OUTPUT or tuple(arms) != prepared.ARMS or spend_stop_usd != 3:
        raise ValueError('Only the frozen Synthea off/on pair with observed USD3 stop is supported.')
    manifest = prep.read(output / 'manifest.json')
    if (manifest['task_id'] != TASK or manifest['arms'] != list(arms)
            or manifest['maximum_requests_total'] != 40 or manifest['max_requests_per_arm'] != 20
            or manifest['automatic_retry'] or manifest['automatic_expansion'] or manifest['grace'] != 0
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')
            or (output / 'paid_execution').exists() or (output / 'trials').exists()):
        raise ValueError('Frozen configuration changed or this diagnostic already started.')
    for arm in arms:
        if manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json'):
            raise ValueError('Offline proof changed.')
        if manifest['paid_commands_without_credentials'][arm] != prepared.command(
                output, arm, preflight=False, task_id=TASK):
            raise ValueError('Prepared command changed.')
    prepared.validate_proofs(output, task_id=TASK)
    if any(prep.digest(prep.ROOT / name) != sha for name, sha in prep.read(output / 'runtime_lock.json').items()):
        raise ValueError('Frozen runtime changed.')


def run():
    output = OUTPUT
    validate(output, arms=prepared.ARMS, spend_stop_usd=3)
    files = [Path(__file__), Path(supervisor.__file__), Path(previous.__file__)]
    hashes = {path.relative_to(prep.ROOT).as_posix(): prep.digest(path) for path in files}
    with zipfile.ZipFile(output / 'paid_supervisor_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(prep.ROOT / name, name)
    with (output / 'paid_authorization.json').open('x', encoding='utf-8') as handle:
        json.dump({'approval_question_id': APPROVAL,
            'answer': 'Allow future routine small-cost diagnostics without repeated prompts.',
            'standing_small_diagnostic_permission': True,
            'received_utc': datetime.now(timezone.utc).isoformat(), 'task_id': TASK,
            'arms': list(prepared.ARMS), 'shared_requests_per_arm': 20, 'maximum_requests_total': 40,
            'observed_spend_stop_usd': 3, 'original_usd20_grant_reset': False,
            'automatic_retry': False, 'automatic_expansion': False,
            'new_direct_dependency_context_added': False,
            'supervisor_runtime_hashes': hashes,
            'supervisor_runtime_zip_sha256': prep.digest(output / 'paid_supervisor_runtime.zip')}, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    prep.write(output / 'launcher_process.json', {'pid': os.getpid(),
        'started_utc': datetime.now(timezone.utc).isoformat(), 'approval_question_id': APPROVAL})
    supervisor.ARMS = prepared.ARMS
    supervisor.validate = validate
    supervisor.command = lambda directory, arm, preflight=False: prepared.command(
        directory, arm, preflight=preflight, task_id=TASK)
    failure = None
    try:
        supervisor.run(output, arms=prepared.ARMS, spend_stop_usd=3)
    except Exception as error:
        failure = type(error).__name__
    finally:
        report = previous.reconcile(output)
        report.update(finished_utc=datetime.now(timezone.utc).isoformat(), failure_type=failure,
            automatic_retry=False, automatic_expansion=False,
            supervisor_unchanged=all(prep.digest(prep.ROOT / name) == sha for name, sha in hashes.items()),
            whole_cohort_accuracy_updated=False)
        prep.write(output / 'terminal_accounting_audit.json', report)
        print(json.dumps(report), flush=True)
    return 1 if failure else 0


if __name__ == '__main__':
    raise SystemExit(run())
