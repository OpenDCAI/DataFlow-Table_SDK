"""Isolated trial variant; same harness, only explicit public dependency hints differ."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))

import run_spider2_module_trial as trial


def hinted_generator(strategy):
    if strategy != 'public_worklist_first':
        raise ValueError('Declared dependency variant requires the opt-in public worklist route.')
    # Product source activation happens in trial.main before this import.
    from worklist_declared_dependencies import DeclaredDependenciesWorklistGenerator
    return DeclaredDependenciesWorklistGenerator


if __name__ == '__main__':
    trial.project_generator_type = hinted_generator
    trial.main()
