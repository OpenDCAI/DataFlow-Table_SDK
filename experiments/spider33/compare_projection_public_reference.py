"""Compare closed component outputs with public starting SQL, never gold SQL."""

import hashlib
import argparse
import json
from pathlib import Path
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import export_sources
from extraction.spider2_dbt.module_context import logical_dependency_context
from extraction.spider2_dbt.public_inputs import compile_public_select
from tableflow.extraction.core.logical_inputs import _query
from tableflow.extraction.core.native_engine import load_native_tables
from tableflow.extraction.core.result_checks import inspect_required_nulls
import duckdb


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(output=None):
    group = ROOT / 'runs/spider33_20261024'
    output = (output or group / 'projection_public_reference_r1.json').resolve()
    if output.exists() or not output.is_relative_to(group.resolve()):
        raise ValueError('Do not overwrite an existing observation.')
    first = group / 'projection_entry_r1'
    scoped = group / 'projection_scope_one_r1'
    plans = [read(root / 'plan.json') for root in (first, scoped)]
    for root in (first, scoped):
        if not (root / 'closed.json').is_file():
            raise ValueError('Observe only closed diagnostics.')
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples/netflix001'
    target = public / plans[0]['arguments']['path']
    if sha(target) != plans[0]['original_public_hashes'][plans[0]['arguments']['path']]:
        raise ValueError('Original public model changed.')
    source_hashes = {str(target): sha(target), str(public / 'netflix.duckdb'): sha(public / 'netflix.duckdb')}
    rows = []
    with tempfile.TemporaryDirectory(prefix='projection-reference-') as cache:
        specs, bindings, _ = export_sources(public, Path(cache))
        tables = load_native_tables(specs)
        lookup = tables['GOOGLE_SHEETS__ORIGINAL_CATEGORIES']
        lookup_profile = {'rows': len(lookup), 'category_null_rows': int(lookup['Category'].isna().sum()),
            'non_null_category_values': list(dict.fromkeys(lookup['Category'].dropna().astype(str)))[:8]}
        public_sql = target.read_text(encoding='utf-8')
        dependencies = logical_dependency_context(public, public_sql, bindings)
        reference = compile_public_select(public_sql, bindings, dependencies.get('public_sources') or [])
        with duckdb.connect(config={'threads': '1', 'memory_limit': '1GB'}) as db:
            for name, frame in tables.items():
                db.register(name, frame)
            db.execute('SET enable_external_access=false')
            timer = threading.Timer(30, db.interrupt)
            timer.start()
            try:
                db.execute('CREATE TEMP VIEW public_reference AS ' + reference)
                wanted = [column[0] for column in db.execute('SELECT * FROM public_reference LIMIT 0').description]
                reference_rows = db.execute('SELECT count(*) FROM public_reference').fetchone()[0]
                jobs = [(first / arm / 'result.json', arm) for arm in ('contract_first', 'proposal')]
                jobs.append((scoped / 'contract_first/result.json', 'scoped_intent'))
                for path, arm in jobs:
                    result = read(path)
                    sql = result['result'].get('written_sql')
                    tree, used = _query(sql)
                    if set(used) - {name.casefold() for name in tables}:
                        raise ValueError('Unexposed input; never execute a file/catalog read.')
                    db.execute('CREATE OR REPLACE TEMP VIEW observed AS ' + tree.sql(dialect='duckdb'))
                    actual_columns = [column[0] for column in db.execute('SELECT * FROM observed LIMIT 0').description]
                    record = {'arm': arm, 'row_count': db.execute('SELECT count(*) FROM observed').fetchone()[0],
                        'columns': actual_columns, 'source_relations': sorted(used), 'result_sha256': sha(path),
                        'missing_reference_columns': sorted(set(wanted) - set(actual_columns))}
                    record['required_null_observation'] = inspect_required_nulls(
                        db.execute('SELECT * FROM observed').fetchdf(), wanted)
                    if not record['missing_reference_columns']:
                        projection = ','.join('"' + name.replace('"', '""') + '"' for name in wanted)
                        difference = db.execute('SELECT count(*) FROM ((SELECT ' + projection + ' FROM observed '
                            'EXCEPT ALL SELECT * FROM public_reference) UNION ALL (SELECT * FROM public_reference '
                            'EXCEPT ALL SELECT ' + projection + ' FROM observed))').fetchone()[0]
                        record['public_reference_symmetric_difference_rows'] = difference
                    rows.append(record)
            finally:
                timer.cancel()
    if any(sha(Path(name)) != value for name, value in source_hashes.items()):
        raise ValueError('Public original inputs changed during observation.')
    report = {'kind': 'closed_module_public_implementation_comparison_not_official_accuracy',
        'model_calls': 0, 'api_cost_usd': 0, 'reference_rows': reference_rows,
        'reference_columns': wanted, 'public_source_hashes': source_hashes, 'rows': rows,
        'original_lookup_profile': lookup_profile,
        'scope': 'Original public model implementation only, not evaluator SQL or guaranteed business truth. '
                 'Different source choice/population/mapping is diagnostic, not a new task score.'}
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'public_source_hashes'}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    main(parser.parse_args().output)
