from copy import deepcopy
import json

import pytest

from probe_proposal_influence import without_proposal, validate_pair, schema_context


def payload():
    doc = {'public_model_contract': {'columns': [{'name': 'id'}]}, 'source_bindings': {'base': ['main', 'base']},
           'untrusted_sql_proposal': 'select wrong_plan from base', 'public_logical_model_context': {'definitions': ['public']}}
    context = {'tables': [{'name': 'base'}], 'required_columns': ['id'], 'semantic_context': json.dumps(doc)}
    return {'model': 'claude-sonnet-5', 'max_tokens': 8192, 'temperature': 0, 'messages': [
        {'role': 'system', 'content': 'Generate SQL.'},
        {'role': 'user', 'content': 'Question:\nReturn ids\n\nSchema context JSON:\n' + json.dumps(context)
         + '\n\nDeterministic planning evidence JSON:\n{"keep":"unchanged"}\nReturn JSON only.'}]}


def test_only_proposal_removed_all_real_context_preserved():
    control = payload()
    copied = deepcopy(control)
    treatment = without_proposal(control)
    validate_pair(control, treatment)
    assert control == copied
    doc = json.loads(schema_context(treatment)[2]['semantic_context'])
    assert doc['untrusted_sql_proposal'] is None
    assert doc['public_logical_model_context'] == {'definitions': ['public']}


@pytest.mark.parametrize('change', ['schema', 'system', 'planning', 'policy'])
def test_mismatched_comparison_rejected_before_any_api(change):
    control = payload()
    treatment = without_proposal(control)
    if change == 'schema':
        lines, index, context = schema_context(treatment)
        context['required_columns'] = ['different']
        lines[index] = json.dumps(context)
        treatment['messages'][1]['content'] = '\n'.join(lines)
    elif change == 'system':
        treatment['messages'][0]['content'] = 'Different system'
    elif change == 'planning':
        treatment['messages'][1]['content'] += '\nNew evidence'
    else:
        treatment['max_tokens'] = 1600
    with pytest.raises(ValueError):
        validate_pair(control, treatment)


def test_no_existing_proposal_is_not_invented_as_a_control():
    with pytest.raises(ValueError, match='proposal is absent'):
        without_proposal(without_proposal(payload()))
