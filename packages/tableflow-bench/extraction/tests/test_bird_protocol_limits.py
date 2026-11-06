"""Diagnostics expose truncation without publishing SQL or changing scores."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import diagnose_bird_protocol_limits as diagnostic


def test_snapshot_summary_does_not_publish_wire_body_or_model_content():
    receipt = {'max_tokens': 500, 'usage_known': True, 'http_status': 200,
               'reported_model': 'deepseek-flash', 'private_payload': 'PRIVATE'}
    snapshot = {'saved_text_truncated': False, 'redacted_wire_text': 'PRIVATE_SQL',
                'choices': [{'finish_reason': 'length', 'content_characters': 0}]}
    result = diagnostic.classify(receipt, snapshot)
    assert result['finish_reason'] == 'length' and result['last_request_max_tokens'] == 500
    assert result['content_characters'] == 0
    assert 'PRIVATE' not in str(result)


@pytest.mark.parametrize('snapshot', [
    {'choices': []}, {'choices': [{}, {}]},
    {'choices': [{}], 'saved_text_truncated': True},
])
def test_incomplete_or_ambiguous_snapshot_is_not_presented_as_complete(snapshot):
    with pytest.raises(ValueError, match='complete'):
        diagnostic.classify({}, snapshot)
