"""Explicit off/on metadata-fragment arm, sharing the same product source."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--contract-fragments-arm', choices=['off', 'on'], required=True)
    options, arguments = parser.parse_known_args()
    import run_spider2_module_trial as trial
    output = Path(arguments[arguments.index('--output') + 1]).resolve()
    if not output.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned trial output required')
    trial.write(output / 'contract_fragments_arm.json', {
        'arm': options.contract_fragments_arm, 'shared_request_limit': 20,
        'calculation_context_enabled': True, 'ordering_context_enabled': True,
        'additional_model_allowance': 0, 'conflicts_abstain': True,
        'compatible_contract_fragments_enabled': options.contract_fragments_arm == 'on'})

    def factory(strategy):
        if strategy != 'public_worklist_first':
            raise ValueError('Explicit worklist strategy required')
        from worklist_contract_fragments import CompatibleContractWorklistGenerator
        CompatibleContractWorklistGenerator.calculation_context_enabled = True
        CompatibleContractWorklistGenerator.ordering_context_enabled = True
        CompatibleContractWorklistGenerator.compatible_contract_fragments_enabled = options.contract_fragments_arm == 'on'
        return CompatibleContractWorklistGenerator

    trial.project_generator_type = factory
    sys.argv = [sys.argv[0], *arguments]
    trial.main()


if __name__ == '__main__':
    main()
