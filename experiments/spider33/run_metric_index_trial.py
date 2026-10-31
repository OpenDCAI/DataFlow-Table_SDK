"""Fixed off/on field-index adapter, otherwise identical calculation contexts."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--metric-index-arm', choices=['off', 'on'], required=True)
    options, arguments = parser.parse_known_args()
    import run_spider2_module_trial as trial
    output = Path(arguments[arguments.index('--output') + 1]).resolve()
    if not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned trial output required.')
    trial.write(output / 'metric_index_arm.json', {
        'arm': options.metric_index_arm, 'calculation_context_enabled': True,
        'ordering_context_enabled': True, 'metric_index_enabled': options.metric_index_arm == 'on',
        'maximum_reference_characters': 6000, 'additional_model_allowance': 0,
        'shared_request_limit': 20, 'full_sql_retained': True})

    def factory(strategy):
        if strategy != 'public_worklist_first':
            raise ValueError('Explicit public worklist strategy required.')
        # The trial activates the selected source namespace before this factory.
        from worklist_metric_index_context import MetricIndexContextWorklistGenerator
        MetricIndexContextWorklistGenerator.calculation_context_enabled = True
        MetricIndexContextWorklistGenerator.ordering_context_enabled = True
        MetricIndexContextWorklistGenerator.metric_index_enabled = options.metric_index_arm == 'on'
        return MetricIndexContextWorklistGenerator
    trial.project_generator_type = factory
    sys.argv = [sys.argv[0], *arguments]
    trial.main()


if __name__ == '__main__':
    main()
