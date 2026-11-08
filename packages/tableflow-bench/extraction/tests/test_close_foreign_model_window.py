"""Pure window construction preserves authorization and rejects mixed attribution."""

import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import close_foreign_model_window as closer
from eval_model_windows import attach_evidence, observed_plan_spend


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(closer.formal, 'ROOT', tmp_path)
    def write(name, body):
        path = tmp_path / name
        path.write_text(json.dumps(body), encoding='utf-8')
        return path
    opening = write('opening.json', {'created_utc': '2026-11-07T10:00:00+00:00',
                                   'closing_quota': {'total_used': 200, 'total_available': 100000000}})
    closing = write('closing.json', {'closing_quota': {'total_used': 300, 'total_available': 99999900}})
    inventory = tmp_path / 'requests.csv'
    inventory.write_text('started_utc,estimated_finished_utc,model\n'
                         '2026-11-07T10:01:00+00:00,2026-11-07T10:01:10+00:00,foreign\n', encoding='utf-8')
    prior = {'model': 'target', 'original_opening_quota': {'total_used': 100, 'total_available': 100000100},
             'authorized_stop_account_units': 350, 'physical_reserve_account_units': 20,
             'evidence_workspace': str(tmp_path), 'foreign_windows': []}
    rows = [{'model': 'foreign', 'start_present': True, 'conflicting_event': False}]
    return prior, opening, closing, inventory, rows


def test_new_closed_window_excludes_foreign_cost_but_never_resets_origin(tmp_path, monkeypatch):
    prior, opening, closing, inventory, rows = setup(tmp_path, monkeypatch)
    frozen = copy.deepcopy(prior)
    evidence = closer.build_evidence(prior, opening, closing, inventory, 'foreign', rows,
                                    '2026-11-07T10:10:00+00:00')
    assert prior == frozen
    assert evidence['original_opening_quota'] == prior['original_opening_quota']
    path = tmp_path / 'evidence.json'
    path.write_text(json.dumps(evidence), encoding='utf-8')
    plan = {'model': 'target', 'opening_quota': prior['original_opening_quota'],
            'observed_stop_usd': 350, 'reserve_usd': 20}
    verified = attach_evidence(plan, path)
    assert observed_plan_spend(verified, closer.formal.read(closing)['closing_quota']) == 100 / 500000
    inventory.write_text('tampered', encoding='utf-8')
    with pytest.raises(ValueError, match='source snapshot changed'):
        attach_evidence(plan, path)


@pytest.mark.parametrize('problem', ['empty', 'target_model', 'mixed', 'missing_start', 'conflict'])
def test_uncertain_attribution_cannot_be_excluded_from_target_cost(tmp_path, monkeypatch, problem):
    prior, opening, closing, inventory, rows = setup(tmp_path, monkeypatch)
    foreign = 'foreign'
    if problem == 'empty':
        rows = []
    elif problem == 'target_model':
        foreign = 'target'
    elif problem == 'mixed':
        rows.append({'model': 'other', 'start_present': True, 'conflicting_event': False})
    elif problem == 'missing_start':
        rows[0]['start_present'] = False
    else:
        rows[0]['conflicting_event'] = True
    with pytest.raises(ValueError):
        closer.build_evidence(prior, opening, closing, inventory, foreign, rows, '2026-11-07T10:10:00+00:00')
