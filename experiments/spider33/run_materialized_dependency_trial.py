"""Explicit experimental trial adapter, unchanged scorer and shared model budget."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))
import run_spider2_module_trial as trial


def generator_type(strategy):
    if strategy != 'public_worklist_first':
        raise ValueError('An explicit public worklist is required.')
    from worklist_materialized_dependencies import MaterializedDependenciesWorklistGenerator
    return MaterializedDependenciesWorklistGenerator


if __name__ == '__main__':
    trial.project_generator_type = generator_type
    trial.main()
