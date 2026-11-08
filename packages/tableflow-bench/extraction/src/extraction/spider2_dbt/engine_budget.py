"""Explicit opt-in execution budgets, never row limits or answer transformations."""

import os
from pathlib import Path


def bridge_execution_policy():
    value = os.environ.get('SPIDER2_DBT_BRIDGE_MEMORY_MIB')
    spill = os.environ.get('SPIDER2_DBT_BRIDGE_SPILL_MIB')
    if value is None:
        if spill is not None:
            raise ValueError('A spill budget requires an explicit bridge memory budget.')
        return None
    if not value.isascii() or not value.isdecimal() or not 64 <= int(value) <= 4096:
        raise ValueError('Bridge memory budget must be 64..4096 MiB.')
    spill = spill or '6144'
    if not spill.isascii() or not spill.isdecimal() or not 64 <= int(spill) <= 16384:
        raise ValueError('Bridge spill budget must be 64..16384 MiB.')
    return {'memory_mib': int(value), 'spill_mib': int(spill), 'threads': 1,
            'data_policy': 'full relations and exact row-bag verification; no sampling or truncation'}


def bridge_connection_config(cache):
    policy = bridge_execution_policy()
    if policy is None:
        return {}
    return {'memory_limit': str(policy['memory_mib']) + 'MiB', 'threads': '1',
            'max_temp_directory_size': str(policy['spill_mib']) + 'MiB',
            'temp_directory': str(Path(cache).resolve() / '.duckdb-spill')}
