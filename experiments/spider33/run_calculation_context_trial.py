"""Fixed off/on adapter; only bounded reference context differs between arms."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))


def owned_trial_directory(value):
    """Compare canonical paths on both sides, including approved data junctions."""
    destination = Path(value).resolve()
    runs = (ROOT / 'runs').resolve(strict=True)
    if destination == runs or not destination.is_relative_to(runs):
        raise ValueError('Owned trial directory required.')
    return destination


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--calculation-context-arm', choices=['off', 'on'], required=True)
    parser.add_argument('--ordering-context-pair', action='store_true')
    options, arguments = parser.parse_known_args()
    import run_spider2_module_trial as trial
    destination = owned_trial_directory(arguments[arguments.index('--output') + 1])
    trial.write(destination / 'calculation_context_arm.json', {'arm': options.calculation_context_arm,
        'maximum_reference_characters': 6000, 'maximum_reference_documents': 1,
        'shared_request_limit': 20, 'additional_model_allowance': 0,
        'calculation_context_enabled': options.ordering_context_pair or options.calculation_context_arm == 'on',
        'ordering_context_enabled': options.ordering_context_pair and options.calculation_context_arm == 'on'})

    def factory(strategy):
        if strategy != 'public_worklist_first':
            raise ValueError('Explicit worklist strategy required.')
        from worklist_calculation_context import CalculationContextWorklistGenerator
        CalculationContextWorklistGenerator.calculation_context_enabled = options.ordering_context_pair or options.calculation_context_arm == 'on'
        CalculationContextWorklistGenerator.ordering_context_enabled = options.ordering_context_pair and options.calculation_context_arm == 'on'
        return CalculationContextWorklistGenerator
    trial.project_generator_type = factory
    sys.argv = [sys.argv[0], *arguments]
    trial.main()


if __name__ == '__main__':
    main()
