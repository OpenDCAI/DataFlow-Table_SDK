"""Safe public discovery entry. Doctor performs no requests or model calls."""

import argparse
import importlib.metadata
import json
import sys


def doctor():
    packages = ('dataflow-table-sdk', 'tableflow-bench', 'duckdb', 'sqlglot',
                'pandas', 'claude-agent-sdk', 'pytest')
    versions = {}
    for name in packages:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return {'python': sys.version.split()[0], 'packages': versions,
            'passed': sys.version_info >= (3, 10) and all(versions.values()),
            'model_calls': 0, 'network_requests': 0,
            'not_checked': ['provider access', 'benchmark data and gold', 'Docker and services',
                            'dbt installation', 'CLI bridge roundtrip', 'fresh model accuracy']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['doctor', 'guide'])
    args = parser.parse_args()
    if args.command == 'doctor':
        result = doctor()
        print(json.dumps(result, indent=2))
        if not result['passed']:
            raise SystemExit(1)
    else:
        print('Start with docs/extraction_freeze_review.md.\n'
              'Lightweight: python -m tableflow_bench.extraction.hdrbench --help\n'
              'BIRD-Interact: python -m tableflow_bench.extraction.bird_interact.cli --help\n'
              'Spider2-DBT: python -m tableflow_bench.extraction.spider2_dbt.cli --help\n'
              'No command here launches a model or automatically loads config.local.py.')


if __name__ == '__main__':
    main()
