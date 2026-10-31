import json

import pytest

from tableflow.extraction.core.portfolio_selection import ExtractionCandidate, select_extraction_candidate


def candidates():
    return [ExtractionCandidate('a', {'output.sql': 'select * from users'}),
            ExtractionCandidate('b', {'output.sql': 'select * from sellers'})]


def select(items=None, judge=None, **kwargs):
    return select_extraction_candidate('Return every registered seller including those without sales.',
        'The seller table defines the requested population.', items or candidates(),
        preferred_id='a', judge=judge, **kwargs)


def test_existing_artifact_only_with_public_citation():
    def judge(messages):
        packet = json.loads(messages[1]['content'])
        assert set(packet) == {'public_request', 'public_documentation', 'candidates'}
        assert 'preferred_id' not in messages[1]['content']
        return {'candidate_id': 'b', 'evidence_quote': 'every registered seller', 'reason': 'Use sellers, not users.'}
    result = select(judge=judge)
    assert result['candidate_id'] == 'b'
    assert result['judge_calls'] == 1
    assert not result['business_correctness_certified']


def test_single_json_fence_is_a_transport_format_not_a_new_judgement():
    raw = '```json\n' + json.dumps({'candidate_id': 'b', 'evidence_quote': 'every registered seller',
                                   'reason': 'Same semantic decision in a code fence.'}) + '\n```'
    result = select(judge=lambda _: raw)
    assert result['candidate_id'] == 'b' and result['judge_calls'] == 1


@pytest.mark.parametrize('answer', [
    'invalid JSON', {'candidate_id': 'b'},
    {'candidate_id': 'b', 'evidence_quote': 'imagined mandatory primary key', 'reason': 'Guess'},
    {'candidate_id': 'select invented SQL', 'evidence_quote': 'every registered seller', 'reason': 'Generate'},
    {'candidate_id': 'b', 'evidence_quote': 'every registered seller', 'reason': 'x', 'score': 1},
])
def test_invalid_or_unsupported_judgement_keeps_preference(answer):
    assert select(judge=lambda _: answer)['candidate_id'] == 'a'


def test_judge_error_is_not_retried():
    calls = []
    def judge(_):
        calls.append(1)
        raise RuntimeError('Do not retry')
    assert select(judge=judge)['reason'] == 'judge_error_kept_preference'
    assert len(calls) == 1


def test_abstention_and_disabled_judge_preserve_preference():
    assert select()['candidate_id'] == 'a'
    result = select(judge=lambda _: {'candidate_id': None, 'evidence_quote': '', 'reason': 'Insufficient evidence'})
    assert result['candidate_id'] == 'a' and result['reason'] == 'judge_abstained'


def test_delivery_and_verified_failures_are_the_only_hard_filters():
    def forbidden(_):
        raise AssertionError('No judge needed')
    items = [ExtractionCandidate('a', {}, delivered=False), candidates()[1]]
    result = select(items, forbidden)
    assert result['candidate_id'] == 'b' and result['judge_calls'] == 0
    items = [ExtractionCandidate('a', {}, verified_violations=('Missing explicit output',)), candidates()[1]]
    assert select(items, forbidden)['candidate_id'] == 'b'
    assert select([ExtractionCandidate('a', {}, False), ExtractionCandidate('b', {}, False)], forbidden)['candidate_id'] is None


def test_packet_overflow_never_truncates_or_calls_judge():
    result = select(judge=lambda _: pytest.fail('No paid call'), maximum_characters=10)
    assert result['reason'] == 'packet_too_large_no_silent_truncation' and result['judge_calls'] == 0


def test_candidate_order_does_not_change_default():
    assert select(list(reversed(candidates())))['candidate_id'] == 'a'


@pytest.mark.parametrize('items', [[], [candidates()[0]], [candidates()[0], candidates()[0]]])
def test_rejects_ambiguous_candidate_sets(items):
    with pytest.raises(ValueError):
        select_extraction_candidate('question', 'docs', items, preferred_id='a')
