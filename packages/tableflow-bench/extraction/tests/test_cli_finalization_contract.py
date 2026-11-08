"""A JSON action agent must not inherit instructions to edit nonexistent files."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from extraction.bird_interact.step_budget import apply_final_phase_guidance
from extraction.bird_interact import claude_messages_bridge, codex_responses_bridge


def test_response_contract_preserves_action_format_without_invented_edit_tool():
    request = {'messages': [{'role': 'user', 'content': 'Original action contract.'}]}
    status = {'used': 20, 'limit': 20, 'remaining': 0, 'final_phase': True}
    apply_final_phase_guidance(request, status, finalization_kind='response')
    assert request['messages'][0]['content'] == 'Original action contract.'
    reminder = request['messages'][-1]['content']
    assert 'originally required format' in reminder and 'final available' in reminder
    assert 'editing tool' not in reminder and 'workspace' not in reminder


def test_existing_workspace_contract_is_unchanged():
    request = {'messages': []}
    apply_final_phase_guidance(request, {'used': 20, 'limit': 20, 'remaining': 0, 'final_phase': True})
    assert 'editing tool now' in request['messages'][-1]['content']


@pytest.mark.parametrize('bridge', [claude_messages_bridge, codex_responses_bridge])
def test_invalid_finalization_contract_is_rejected_before_server_or_dispatch(bridge):
    with pytest.raises(ValueError, match='finalization contract'):
        bridge.create_app(upstream_base='http://offline.invalid/v1', api_key='offline',
                          allowed_models=['offline-model'], finalization_kind='invent-a-tool')
