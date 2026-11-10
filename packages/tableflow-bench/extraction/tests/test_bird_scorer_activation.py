from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from activate_scorer_compat import covered_history, validate_reference
import activate_scorer_compat as activation
from run_comparison import run
from service_host import configure_scorer
from runtime_common import read, write


def test_maintenance_marker_prevents_dispatch_before_credentials_or_quota(tmp_path):
    (tmp_path / 'scorer-maintenance.json').write_text('{}')
    with pytest.raises(ValueError, match='no new task or model dispatch'):
        run(tmp_path, {})


def test_legacy_service_has_no_implicit_grader_change():
    assert configure_scorer(None, {}) == {'revision': 'legacy_unchanged'}
    with pytest.raises(ValueError, match='Unsupported'):
        configure_scorer(None, {'scorer_compatibility_revision': 'unknown'})
    with pytest.raises(ValueError, match='differs'):
        configure_scorer(None, {'scorer_compatibility_revision': 'postgres_operator_connection_r1',
                                'scorer_compatibility_sha256': 'wrong-source'})


def test_full_reference_evidence_is_required_before_maintenance(monkeypatch):
    monkeypatch.setattr(activation.transport, 'digest', lambda _: 'verified')
    gate = {'completed_cases': 300, 'model_requests': 0, 'eligible_for_historical_submission_audit': True,
            'phase_losses': [], 'runtime_or_cleanup_errors': [], 'compat_source_sha256': 'verified'}
    validate_reference(gate)
    for change in ({'completed_cases': 299}, {'model_requests': 1}, {'phase_losses': ['lost']},
                   {'compat_source_sha256': 'changed'}):
        with pytest.raises(ValueError):
            validate_reference({**gate, **change})


def test_every_newly_closed_affected_trajectory_requires_matching_feedback_evidence():
    check = {'arm': 'current', 'task_id': 'a', 'source_attempt': 1, 'actions': [{'sql': 'SELECT 1'}]}
    report = {'feedback_equivalent_on_snapshot': True, 'real_model_calls': 0}
    covered_history([check], [dict(check)], report)
    with pytest.raises(ValueError, match='Newly closed'):
        covered_history([check, {**check, 'task_id': 'b'}], [check], report)
    with pytest.raises(ValueError, match='Newly closed'):
        covered_history([{**check, 'actions': [{'sql': 'different'}]}], [check], report)
    with pytest.raises(ValueError, match='feedback'):
        covered_history([check], [check], {**report, 'feedback_equivalent_on_snapshot': False})


def test_prepare_writes_complete_plan_before_admission_marker(tmp_path, monkeypatch):
    run = tmp_path / 'run'
    gate = tmp_path / 'gate.json'
    module = Path(activation.__file__).with_name(activation.MODULE)
    write(gate, {'completed_cases': 300, 'model_requests': 0,
                 'eligible_for_historical_submission_audit': True,
                 'phase_losses': [], 'runtime_or_cleanup_errors': [],
                 'compat_source_sha256': activation.transport.digest(module)})
    def base_prepare(run, coordinator):
        write(run / 'runtime_revisions' / activation.REVISION / 'plan.json',
              {'coordinator_pid': coordinator, 'replacement_sha256': {}})
    monkeypatch.setattr(activation.transport, 'prepare', base_prepare)
    monkeypatch.setattr(activation.transport, 'REVISION', 'test-reset-afterwards')
    monkeypatch.setattr(activation, 'live', lambda _: True)
    activation.prepare(run, 100, gate)
    plan = read(run / 'runtime_revisions' / activation.REVISION / 'plan.json')
    assert plan['wrapper_source_sha256'] == activation.transport.digest(Path(activation.__file__))
    assert read(run / 'scorer-maintenance.json')['coordinator_pid'] == 100
    assert (run / 'runtime_revisions' / activation.REVISION / activation.MODULE).is_file()
