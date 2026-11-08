"""Offline public-SQL replay for frozen SQLGlot scope compatibility failures."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
from importlib.metadata import version
import json
from pathlib import Path
import shutil
import subprocess
import sys
import types

import run_claude_our_formal as formal

MODULE = Path('tableflow/extraction/core/output_contract.py')
REVIEWED_REVISION = '3102a594ca8ce755b448aa5add74ed4dbe6c2956'
TASKS = ('provider001', 'quickbooks001', 'quickbooks002')


def load_contract(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def interface(module, sql):
    try:
        result = module.declared_projection_columns(sql)
        return {'columns': result, 'error': None}
    except Exception as error:
        return {'columns': None, 'error': type(error).__name__, 'message': str(error)}


def context_module(source, prefix, contract):
    package = types.ModuleType(prefix)
    package.__path__ = [str(source / MODULE.parent)]
    sys.modules[prefix] = package
    sys.modules[prefix + '.output_contract'] = contract
    return load_contract(source / MODULE.parent / 'context_retrieval.py', prefix + '.context_retrieval')


def ranking_replay(source, candidate, before, after, root):
    contexts = [context_module(source, '_compatibility_old_context', before),
                context_module(candidate, '_compatibility_new_context', after)]
    rows = []
    tasks = {row['instance_id']: row for row in (json.loads(line) for line in
        (root / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines() if line.strip())}
    for task in TASKS:
        definitions = [{'name': Path(name).stem, 'path': name, 'sql': sql,
                        'source_sha256': hashlib.sha256(sql.encode()).hexdigest()}
                       for _, name, sql in public_sql(root, [task])]
        interfaces = [after.declared_projection_columns(row['sql']) for row in definitions]
        required = next((columns for columns in interfaces if columns), [])
        states = []
        for context in contexts:
            try:
                packet = context.rank_calculation_definitions(tasks[task]['instruction'], required, definitions)
                states.append({'error': None, 'documents': len(packet['documents']),
                               'encoded_characters': packet['encoded_characters'],
                               'maximum_characters': packet['maximum_characters']})
            except Exception as error:
                states.append({'error': type(error).__name__})
        if states[1]['error'] or states[1]['documents'] > 1 or states[1]['encoded_characters'] > 6000:
            raise ValueError('The real retrieval layer did not retain its frozen public-context bounds.')
        rows.append({'task_id': task, 'before': states[0], 'after': states[1],
                     'exact_failed_prompt_restoration': False, 'model_calls': 0})
    return rows


def public_sql(root, tasks):
    for task in tasks:
        directory = root / 'examples' / task / 'models'
        for file in sorted(directory.rglob('*.sql')):
            if 'dbt_packages' not in file.parts:
                yield task, file.relative_to(root).as_posix(), file.read_text(encoding='utf-8', errors='replace')


def failure_inventory(root):
    rows = []
    families = [('gpt-5.6-terra', 'latest_our_gpt_repeats_20261106'),
                ('claude-sonnet-5', 'latest_our_claude_repeats_20261105')]
    for model, family in families:
        units = sorted((root / 'runs' / family).glob('replicate-*'))
        if len(units) > 64:
            raise ValueError('Review the explicit bounded runtime-failure inventory scope.')
        for unit in units:
            for task in TASKS:
                directory = unit / 'spider' / (task + '__enhanced')
                log = directory / 'trial.stdout.log'
                if not log.is_file() or "AttributeError: 'Scope' object has no attribute 'set_operation_scopes'" not in log.read_text(
                        encoding='utf-8', errors='replace'):
                    continue
                trial = directory / 'trial'
                journals = [p for p in trial.rglob('*.jsonl') if p.parent.name in ('attempt-starts', 'usage-ledger')]
                rows.append({'model': model, 'run': int(unit.name[10:12]), 'task_id': task,
                    'source_unit': unit.name, 'trace_sha256': formal.digest(log),
                    'trial_config_sha256': formal.digest(trial / 'trial_config.json'),
                    'recorded_request_journal_events': sum(sum(bool(line.strip()) for line in p.read_text(
                        encoding='utf-8').splitlines()) for p in journals),
                    'scope': 'Recorded trial requests only; not a claim about external key ownership or total account billing.'})
    return rows


def stage(source, output):
    if output.exists():
        raise ValueError('Fresh compatibility evidence required; do not replace a frozen source.')
    output.mkdir(parents=True)
    candidate = output / 'candidate_source'
    shutil.copytree(source, candidate, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    replacement = subprocess.check_output(['git', 'show', REVIEWED_REVISION + ':src/' + MODULE.as_posix()],
                                          cwd=formal.ROOT)
    (candidate / MODULE).write_bytes(replacement)
    before = {p.relative_to(source).as_posix(): formal.digest(p) for p in source.rglob('*.py')}
    after = {p.relative_to(candidate).as_posix(): formal.digest(p) for p in candidate.rglob('*.py')}
    changed = [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]
    if changed != [MODULE.as_posix()]:
        raise ValueError('Only the reviewed generic scope compatibility module may change.')
    formal.write(output / 'source_amendment.json', {'kind': 'generic_scope_compatibility_not_prompt_upgrade',
        'source_revision': REVIEWED_REVISION, 'changed_files': changed, 'before_sha256': before,
        'after_sha256': after, 'model_calls_by_staging': 0,
        'scope': 'Only a frozen-source compatibility amendment. No old result or old runtime lock is changed.'})
    return candidate


def audit(source, output, public_output):
    if public_output.exists():
        raise ValueError('Preserve earlier public evidence cutoffs.')
    source = source.resolve(strict=True)
    candidate = stage(source, output)
    before = load_contract(source / MODULE, '_frozen_projection_replay')
    after = load_contract(candidate / MODULE, '_reviewed_projection_replay')
    root = formal.ROOT / 'external/spider2-upstream/spider2-dbt'
    rows = []
    for task, name, sql in public_sql(root, TASKS):
        old, new = interface(before, sql), interface(after, sql)
        rows.append({'task_id': task, 'public_path': name, 'public_sql_sha256': hashlib.sha256(sql.encode()).hexdigest(),
                     'before': old, 'after': new})
    controls = [
        ('explicit_projection', 'SELECT account_id, amount FROM ledger', ['account_id', 'amount']),
        ('positional_union', 'SELECT account_id, amount FROM ledger UNION ALL SELECT id, value FROM archive', ['account_id', 'amount']),
        ('ambiguous_union_by_name', 'SELECT account_id FROM ledger UNION BY NAME SELECT id FROM archive', []),
        ('physical_wildcard', 'SELECT * FROM ledger', []),
        ('unresolved_template', 'SELECT {{ anything() }} FROM ledger', []),
        ('nested_cte_union', 'WITH x AS (SELECT id AS item_id FROM a UNION ALL SELECT id FROM b) SELECT * FROM x', ['item_id']),
    ]
    control_rows = [{'case': name, 'expected_columns': expected,
                     'before': interface(before, sql), 'after': interface(after, sql)}
                    for name, sql, expected in controls]
    if any(row['after']['error'] or row['after']['columns'] != row['expected_columns'] for row in control_rows):
        raise ValueError('The compatibility amendment failed its conservative interface controls.')
    if any(row['after']['error'] for row in rows):
        raise ValueError('The reviewed module still fails on the original public project SQL.')
    affected = [row for row in rows if row['before']['error']]
    result = {'kind': 'offline_scope_compatibility_replay_not_benchmark_scores',
        'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'candidate_amendment_sha256': formal.digest(output / 'source_amendment.json'),
        'reviewed_source_revision': REVIEWED_REVISION, 'changed_product_files': [MODULE.as_posix()],
        'package_versions': {name: version(name) for name in ('sqlglot', 'duckdb', 'pandas')},
        'before_module_sha256': formal.digest(source / MODULE), 'after_module_sha256': formal.digest(candidate / MODULE),
        'tasks': list(TASKS), 'public_models_replayed': len(rows), 'before_errors': len(affected),
        'after_errors': 0, 'public_rows': rows, 'controls': control_rows,
        'original_failed_trials': failure_inventory(formal.ROOT),
        'actual_retrieval_layer_replay': ranking_replay(source, candidate, before, after, root),
        'original_formal_results_changed': False,
        'limitation': 'Proves generic interface compatibility, not task correctness. No new SQL is generated '
                      'and no old model answer is invented. Full task recovery still requires a separately '
                      'identified amended run with the same 20-call cap and original financial budget.'}
    formal.write(output / 'offline_readout.json', result)
    formal.write(public_output, result)
    print(json.dumps({key: result[key] for key in ('public_models_replayed', 'before_errors', 'after_errors', 'model_calls')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--public-output', type=Path, required=True)
    args = parser.parse_args()
    audit(args.source, args.output.resolve(), args.public_output.resolve())
