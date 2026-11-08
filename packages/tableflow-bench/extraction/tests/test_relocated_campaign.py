"""Moving a recovery output must not change its accepted product or financial origin."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import run_our_model_formal as formal


def campaign(tmp_path):
    (tmp_path / 'src/tableflow').mkdir(parents=True)
    original, recovery = tmp_path / 'runs/original', tmp_path / 'runs/another-goal/recovery'
    original.mkdir(parents=True)
    recovery.mkdir(parents=True)
    profile = {'authorization_source': 'explicit_user_reply', 'question_id': 'test',
               'source_commit': 'frozen', 'new_measurement_campaign': True}
    source = {'model': 'test-model', 'opening_quota': {'total_used': 123},
              'explicit_product_profile': profile, 'product_fingerprint': {'agent.py': 'digest'}}
    plan = {**source, 'campaign': str(original)}
    (original / 'campaign.json').write_text(json.dumps(source))
    (recovery / 'manifest.json').write_text(json.dumps(plan))
    return recovery, plan


def test_relocated_recovery_resolves_original_authorized_campaign(tmp_path):
    root, _ = campaign(tmp_path)
    assert formal.accepted_product(root) == {'agent.py': 'digest'}


@pytest.mark.parametrize('key,value', [('model', 'another-model'),
                                      ('opening_quota', {'total_used': 124}),
                                      ('explicit_product_profile', {'source_commit': 'other'})])
def test_relocated_recovery_cannot_change_origin_model_or_authorization(tmp_path, key, value):
    root, plan = campaign(tmp_path)
    plan[key] = value
    (root / 'manifest.json').write_text(json.dumps(plan))
    with pytest.raises(ValueError, match='authorization changed'):
        formal.accepted_product(root)


def test_relocated_recovery_rejects_external_campaign_pointer(tmp_path):
    root, plan = campaign(tmp_path)
    plan['campaign'] = str(tmp_path.parent / 'unrelated-workspace')
    (root / 'manifest.json').write_text(json.dumps(plan))
    with pytest.raises(ValueError, match='own workspace'):
        formal.accepted_product(root)
