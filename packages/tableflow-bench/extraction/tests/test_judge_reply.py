import pytest

from tableflow.extraction.core.judge_reply import decode_judge_reply


@pytest.mark.parametrize('text', ['{"candidate_id":"A"}', '```json\n{"candidate_id":"A"}\n```',
                                '```\n{"candidate_id":"A"}\n```', '```JSON\n{"candidate_id":"A"}\n```'])
def test_exact_json_object_is_preserved(text):
    assert decode_judge_reply(text) == {'candidate_id': 'A'}


@pytest.mark.parametrize('text', ['Before\n```json\n{}\n```', '```json\n{}\n```\nAfter',
                                '```python\n{}\n```', '```json\n{}\n```\n```json\n{}\n```',
                                '{"candidate_id":', '{"candidate_id":"A"} {"candidate_id":"B"}'])
def test_never_extracts_arbitrary_substrings_or_repairs_truncated_responses(text):
    with pytest.raises(ValueError):
        decode_judge_reply(text)
