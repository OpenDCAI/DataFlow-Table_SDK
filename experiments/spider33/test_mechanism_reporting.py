import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('provided_mechanism_reporting',
    ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def cached():
    return {'mechanism': 'provided_result_reuse_not_sql_reasoning'}


def test_original_input_pipeline_is_never_labeled_sql_reasoning():
    assert MODULE.delivery_mechanism({'pipeline': 'provided_input_database_reuse_baseline'}) == 'provided_input_only'


def test_cached_relations_with_outer_agent_are_not_native_sql_generation():
    assert MODULE.delivery_mechanism({'extraction_module_calls': [cached()]}) == 'provided_relations_only'


def test_mixed_and_model_only_are_distinguished():
    assert MODULE.delivery_mechanism({'extraction_module_calls': [cached(), {'last_sql': 'SELECT 1'}]}) == 'mixed_sql_and_reuse'
    assert MODULE.delivery_mechanism({'extraction_module_calls': [{'last_sql': 'SELECT 1'}]}) == 'modeled_sql'
    assert MODULE.delivery_mechanism({}) == 'unclassified_or_failed'


def test_summary_breakdown_does_not_merge_baseline_into_modeled_scores():
    jobs = [
        {'state': 'completed', 'delivery_mechanism': 'provided_input_only', 'score': 1, 'submitted': 1},
        {'state': 'completed', 'delivery_mechanism': 'modeled_sql', 'score': 0, 'submitted': 1},
        {'state': 'queued', 'delivery_mechanism': 'modeled_sql', 'score': 1}]
    result = MODULE.mechanism_metrics(jobs)
    assert result['provided_input_only']['correct'] == 1
    assert result['modeled_sql']['correct'] == 0
    assert result['modeled_sql']['completed'] == 1


def test_scorer_unknown_is_visible_separately():
    result = MODULE.mechanism_metrics([{'state': 'completed', 'delivery_mechanism': 'provided_input_only',
        'score': 0, 'submitted': 1, 'scorer_error': True}])
    assert result['provided_input_only']['scorer_unknown'] == 1
