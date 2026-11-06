"""Protocol capability options are explicit, source-checked, and never model switches."""

import importlib.util
from pathlib import Path
import sys

import pytest


DIRECTORY = Path(__file__).resolve().parents[4] / 'experiments/bird_interact'
sys.path.insert(0, str(DIRECTORY))
spec = importlib.util.spec_from_file_location('shared_product_option_test', DIRECTORY / 'agent_job.py')
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)


def test_empty_options_leave_historical_sources_unchanged():
    assert job.product_protocol_options({}, 'control52', {}) == {}


def test_supported_options_are_scoped_to_the_admitted_candidate_only():
    config = {'product_protocol_options_by_arm': {'current': {'allow_eof_object_closure': True}}}
    assert job.product_protocol_options(config, 'control52', {}) == {}
    assert job.product_protocol_options(config, 'current', {'allow_eof_object_closure': None}) == {
        'allow_eof_object_closure': True}


def test_unsupported_old_product_signature_does_not_silently_ignore_the_option():
    with pytest.raises(ValueError):
        job.product_protocol_options({'product_protocol_options_by_arm': {
            'current': {'allow_eof_object_closure': True}}}, 'current', {})


@pytest.mark.parametrize('values', [{'model': 'another-model'}, {'max_turns': 100},
    {'allow_eof_object_closure': 'false'}, {'format_retry_max_output_tokens': -1},
    {'format_retry_max_output_tokens': True}, [], 'false'])
def test_hidden_model_budget_or_bad_policy_overrides_are_rejected(values):
    with pytest.raises(ValueError):
        job.product_protocol_options({'product_protocol_options_by_arm': {'current': values}},
            'current', {'allow_eof_object_closure': None, 'format_retry_max_output_tokens': None})
