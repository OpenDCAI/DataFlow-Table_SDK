"""Verify an explicit operational-only transition without rewriting old locks."""

import json
from pathlib import Path

ALLOWED = {
    'experiments/spider33/run_calculation_context_trial.py',
    'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py',
    'experiments/run_claude_our_formal.py',
    'experiments/bird_interact/run_comparison.py',
}


def transitioned_lock(previous, runtime, amendment, digest):
    old = json.loads((previous / 'runtime_lock.json').read_text(encoding='utf-8'))
    if amendment is None:
        result = old
    else:
        value = json.loads(Path(amendment).read_text(encoding='utf-8'))
        if (value['prior_runtime_lock_sha256'] != digest(previous / 'runtime_lock.json')
                or Path(value['runtime']).resolve() != runtime.resolve()
                or value.get('product_unchanged') is not True
                or value.get('model_policy_unchanged') is not True
                or not value['changes'] or not set(value['changes']).issubset(ALLOWED)):
            raise ValueError('Out-of-scope operational runtime amendment.')
        result = dict(old)
        for name, change in value['changes'].items():
            if name not in old or old[name] != change['before']:
                raise ValueError('Operational amendment does not match its prior lock.')
            result[name] = change['after']
        for name, expected in value.get('controller_dependencies', {}).items():
            if (name in old or not name.startswith('experiments/')
                    or '..' in Path(name).parts or Path(name).is_absolute()):
                raise ValueError('Unsafe additional controller dependency.')
            result[name] = expected
    for name, expected in result.items():
        if digest(runtime / name) != expected:
            raise ValueError('Frozen runtime changed: ' + name)
    return result
