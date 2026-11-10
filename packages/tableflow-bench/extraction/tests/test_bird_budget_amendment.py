"""A higher approved ceiling must retain the old cumulative billing origin."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import resume_bird_formal as recovery


def inputs(tmp_path):
    old = {'model': 'claude-sonnet-5', 'observed_stop_usd': 100, 'reserve_usd': 20,
           'opening_quota': {'total_used': 122832680}}
    amendment = {'model': old['model'], 'user_confirmed': True,
                 'authorization_source': 'explicit_user_reply', 'question_id': 'approved-question',
                 'campaign_root': str(tmp_path), 'previous_observed_stop_usd': 100,
                 'new_observed_stop_usd': 200, 'reserve_usd': 20,
                 'opening_quota': dict(old['opening_quota'])}
    return old, tmp_path / 'old-run', amendment


def test_explicit_increase_preserves_origin(tmp_path):
    old, previous, amendment = inputs(tmp_path)
    assert recovery.amended_limit(old, previous, amendment) == 200
    assert old['observed_stop_usd'] == 100 and old['opening_quota']['total_used'] == 122832680
    assert recovery.amended_limit(old, previous, None) == 100
    old['observed_stop_usd'] = 200
    assert recovery.amended_limit(old, previous, amendment) == 200


@pytest.mark.parametrize('field,value', [('user_confirmed', False), ('new_observed_stop_usd', 99),
    ('new_observed_stop_usd', True), ('new_observed_stop_usd', float('nan')),
    ('reserve_usd', 0), ('model', 'gpt-5.6-terra'), ('opening_quota', {'total_used': 150000000})])
def test_invalid_amendments_fail_closed(tmp_path, field, value):
    old, previous, amendment = inputs(tmp_path)
    amendment[field] = value
    with pytest.raises(ValueError, match='budget amendment'):
        recovery.amended_limit(old, previous, amendment)


def test_cannot_apply_to_another_campaign(tmp_path):
    old, previous, amendment = inputs(tmp_path)
    with pytest.raises(ValueError, match='out-of-scope'):
        recovery.amended_limit(old, tmp_path.parent / 'other-campaign', amendment)


def test_approved_300_ceiling_does_not_reset_200_origin_or_other_policies(tmp_path):
    old, previous, amendment = inputs(tmp_path)
    old['observed_stop_usd'] = 200
    amendment.update(previous_observed_stop_usd=200, new_observed_stop_usd=300)
    before = dict(old['opening_quota'])
    assert recovery.amended_limit(old, previous, amendment) == 300
    assert old['opening_quota'] == before and old['reserve_usd'] == 20
    assert old['observed_stop_usd'] == 200
