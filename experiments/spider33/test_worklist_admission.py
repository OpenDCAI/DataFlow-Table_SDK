"""No paid calls, no score-based admission and no shrinking the cohort."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

import admit_worklist_validation as admission
import prepare_worklist_validation as preparation


def queue_module():
    return admission.launch.load('tested_admission_queue', preparation.SCRIPTS / 'run_spider2_module_paired.py')


def proofs(tmp_path):
    jobs = [{'id': 'a__enhanced', 'task_id': 'a', 'profile': 'enhanced', 'state': 'queued', 'phase': 'preflight'},
            {'id': 'b__enhanced', 'task_id': 'b', 'profile': 'enhanced', 'state': 'queued', 'phase': 'preflight'}]
    first = {'task_id': 'a', 'profile': 'enhanced', 'model_calls': 0, 'ready_for_model': True}
    second = {'task_id': 'b', 'profile': 'enhanced', 'model_calls': 0,
              'gold_self_match': {'success': False, 'error': 'official_gold_self_match_timeout'}}
    root = tmp_path / 'original'
    locks = {}
    for job, proof in zip(jobs, [first, second]):
        file = root / job['id'] / 'preflight/preflight.json'
        preparation.write(file, proof)
        locks[job['id']] = preparation.digest(file)
    return jobs, root, locks


def test_ready_jobs_run_without_repeating_gates_but_blocked_task_is_retained(tmp_path):
    jobs, root, locks = proofs(tmp_path)
    queue_module().reuse_offline_proofs(jobs, tmp_path / 'paid', root, locks, allow_self_test_timeout=True)
    assert len(jobs) == 2
    assert jobs[0]['state'] == 'queued' and jobs[0]['phase'] == 'trial'
    assert jobs[1]['state'] == 'preflight_blocked'
    assert jobs[1]['model_dispatch_allowed'] is False
    assert jobs[1]['excluded_from_denominator'] is False
    assert 'score' not in jobs[1]
    assert (tmp_path / 'paid/a__enhanced/preflight/preflight.json').is_file()


def test_default_does_not_waive_failed_gate_and_validates_all_before_copying(tmp_path):
    jobs, root, locks = proofs(tmp_path)
    with pytest.raises(ValueError, match='failed for another reason'):
        queue_module().reuse_offline_proofs(jobs, tmp_path / 'paid', root, locks)
    assert not (tmp_path / 'paid').exists()
    assert all(job['phase'] == 'preflight' for job in jobs)


@pytest.mark.parametrize('change', ['hash', 'identity', 'paid', 'different_failure', 'cohort'])
def test_no_changed_proof_wrong_job_or_unrelated_error_can_bypass_gate(tmp_path, change):
    jobs, root, locks = proofs(tmp_path)
    file = root / 'b__enhanced/preflight/preflight.json'
    proof = preparation.read(file)
    if change == 'identity':
        proof['task_id'] = 'some_other_task'
    elif change == 'paid':
        proof['model_calls'] = 1
    elif change == 'different_failure':
        proof['gold_self_match']['error'] = 'invalid_gold_or_data'
    if change in {'identity', 'paid', 'different_failure'}:
        preparation.write(file, proof)
        locks['b__enhanced'] = preparation.digest(file)
    elif change == 'hash':
        file.write_text('{}')
    else:
        locks.pop('b__enhanced')
    with pytest.raises(ValueError):
        queue_module().reuse_offline_proofs(jobs, tmp_path / 'paid', root, locks, allow_self_test_timeout=True)
    assert not (tmp_path / 'paid').exists()


def test_admitted_command_preserves_model_generation_budgets_and_original_source(tmp_path):
    preparation.write(tmp_path / 'admission_manifest.json', {'frozen_source': 'original_frozen_source'})
    command = admission.command(tmp_path)
    expected = {'--workers': '4', '--max-model-steps': '20', '--module-generation-mode': 'contract_first',
        '--module-project-strategy': 'public_worklist_first', '--maximum-spend-quota': '10000000',
        '--minimum-remaining-quota': '25000000', '--module-request-timeout-seconds': '600',
        '--project-request-timeout-seconds': '600', '--scorer-timeout-seconds': '360',
        '--control-source': 'original_frozen_source', '--enhanced-source': 'original_frozen_source'}
    for flag, value in expected.items():
        assert command[command.index(flag) + 1] == value
    assert '--run-models' in command and '--allow-offline-self-test-timeout' in command
    assert '--resume' not in command


def test_no_reuse_of_spent_full_cohort_grant(tmp_path):
    with patch.object(admission.launch, 'authorization_marker', return_value=tmp_path), \
            pytest.raises(ValueError, match='already used'):
        admission.validate(admission.ROOT / 'runs/not_used', admission.launch.CONSENT_ID, 1240)
