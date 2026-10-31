"""Explicit off/on wrapper around the unchanged isolated shared20 task runner."""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))


def generator_type(strategy, arm):
    if strategy != 'public_worklist_first' or arm not in {'off', 'on'}:
        raise ValueError('Only the declared public-contract comparison is supported.')
    # The worker activates its frozen product before this function is called.
    if arm == 'on':
        from worklist_public_output_contracts import PublicOutputContractWorklistGenerator
        return PublicOutputContractWorklistGenerator
    from worklist_first_generator import WorklistFirstGenerator
    return WorklistFirstGenerator


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--public-contract-arm', choices=['off', 'on'], required=True)
    options, arguments = parser.parse_known_args()
    import run_spider2_module_trial as trial
    destination = Path(arguments[arguments.index('--output') + 1]).resolve()
    if not destination.is_relative_to(ROOT / 'runs'):
        raise ValueError('Only an owned isolated trial directory is supported.')
    trial.write(destination / 'public_contract_arm.json', {
        'arm': options.public_contract_arm,
        'factory': 'PublicOutputContractWorklistGenerator' if options.public_contract_arm == 'on' else 'WorklistFirstGenerator',
        'shared_request_limit': 20, 'additional_model_allowance': 0})
    trial.project_generator_type = lambda strategy: generator_type(strategy, options.public_contract_arm)
    sys.argv = [sys.argv[0], *arguments]
    trial.main()


if __name__ == '__main__':
    main()
