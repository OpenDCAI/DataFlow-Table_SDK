"""Observe public constraints on immutable completed submissions, no model/scorer calls."""

import argparse
from collections import Counter
import json
from pathlib import Path
import threading
from unittest.mock import patch

import duckdb

from extraction.spider2_dbt.module_adapter import model_contract
from public_output_test_contract import derive_output_contract
from tableflow.extraction.core.output_contract import column_name_key
import prepare_worklist_validation as prep
import resume_worklist_unstarted as resume
import summarize_worklist_continuation as combined

ROOT = prep.ROOT


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def check_relation(database, schema, table, contract):
    relation = quote(schema) + '.' + quote(table)
    columns = database.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=? AND table_name=?',
                               [schema, table]).fetchall()
    key = lambda name: column_name_key(name, case_sensitive=False)
    actual = {key(row[0]) for row in columns}
    missing = [name for name in contract['required_columns'] if key(name) not in actual]
    violations = [{'kind': 'missing_columns', 'columns': missing}] if missing else []
    for name in contract['not_null']:
        if key(name) not in actual:
            continue
        count = database.execute('SELECT COUNT(*) FROM ' + relation + ' WHERE ' + quote(name) + ' IS NULL').fetchone()[0]
        if count:
            violations.append({'kind': 'not_null', 'columns': [name], 'violating_rows': count})
    for names in contract['unique']:
        if any(key(name) not in actual for name in names):
            continue
        selected = ','.join(quote(name) for name in names)
        where = ' AND '.join(quote(name) + ' IS NOT NULL' for name in names)
        count = database.execute('SELECT COALESCE(SUM(n),0) FROM (SELECT COUNT(*) AS n FROM ' + relation
            + ' WHERE ' + where + ' GROUP BY ' + selected + ' HAVING COUNT(*)>1)').fetchone()[0]
        if count:
            violations.append({'kind': 'unique', 'columns': names, 'violating_rows': int(count)})
    return {'status': 'violated' if violations else 'passed', 'violations': violations,
            'sql_null_semantics': True, 'not_a_business_correctness_check': True}


def trial_roots(output):
    roots, seen = [], set()
    while True:
        output = output.resolve()
        if output in seen or not output.is_relative_to(ROOT / 'runs'):
            raise ValueError('Unsafe continuation history.')
        seen.add(output)
        roots.append(output / 'paid_controller')
        if output == resume.ORIGINAL:
            return roots
        receipt = prep.read(output / 'continuation.json')
        output = Path(receipt.get('previous', receipt['original']))


def verified_summary(job):
    source = (ROOT / job['summary_path']).resolve()
    if (not source.is_relative_to(ROOT / 'runs') or source.name != 'summary.json'
            or prep.digest(source) != job['summary_sha256']):
        raise ValueError('An unchanged owned immutable summary is required.')
    summary = prep.read(source)
    if summary['task_id'] != job['task_id'] or summary['score']['correct'] != job['score']:
        raise ValueError('Summary identity or score disagrees with the closed report.')
    return source


def audit(output, *, closed_report=None):
    progress = prep.read(closed_report) if closed_report else combined.summarize(output)
    roots = [] if closed_report else trial_roots(output)
    results = []
    for job in progress['jobs']:
        if not combined.valid_completed_outcome(job):
            continue
        files = ([verified_summary(job)] if closed_report else
                 [root / job['id'] / 'trial/summary.json' for root in roots
                  if (root / job['id'] / 'trial/summary.json').is_file()])
        if len(files) != 1:
            raise ValueError('Each completed task must have exactly one immutable summary.')
        summary, trial = prep.read(files[0]), files[0].parent
        models = list(dict.fromkeys(row['model_path'].replace('\\', '/')
            for row in summary['record'].get('metadata', {}).get('extraction_module_calls', []) if row.get('model_path')))
        databases = list((trial / 'submission' / job['task_id']).rglob('*.duckdb'))
        row = {'task_id': job['task_id'], 'official_correct': bool(job.get('score')), 'models': []}
        if len(databases) != 1 or databases[0].stat().st_size > 512 * 1024 ** 2:
            row['unverified'] = 'missing_ambiguous_or_large_candidate_database'
            results.append(row)
            continue
        public = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / job['task_id']
        with duckdb.connect(str(databases[0]), read_only=True, config={'threads': 1}) as database:
            relations = database.execute('SELECT table_schema,table_name FROM information_schema.tables').fetchall()
            for model in models:
                path = (public / model).resolve()
                if not path.is_relative_to(public.resolve()) or path.suffix != '.sql':
                    raise ValueError('Unexpected public model path.')
                declaration = model_contract(public, path)
                record = {'model_path': model, 'model_name': path.stem}
                try:
                    proposed = derive_output_contract(declaration)
                except ValueError:
                    record['status'] = 'unverified_public_interface'
                    row['models'].append(record)
                    continue
                record['public_constraint_evidence'] = proposed['evidence']
                record['unsupported_tests'] = proposed['unsupported']
                contract = proposed['output_contract']
                record['has_strong_public_constraints'] = bool(contract['not_null'] or contract['unique'])
                matches = [item for item in relations if item[1].casefold() == path.stem.casefold()]
                if len(matches) != 1:
                    record['status'] = 'unverified_relation_identity'
                    row['models'].append(record)
                    continue
                timer = threading.Timer(5, database.interrupt)
                timer.start()
                try:
                    record.update(check_relation(database, *matches[0], contract))
                except duckdb.Error as error:
                    record.update(status='unverified_query', error_type=type(error).__name__)
                finally:
                    timer.cancel()
                    timer.join()
                row['models'].append(record)
        row['any_supported_constraint_violated'] = any(model.get('status') == 'violated' for model in row['models'])
        results.append(row)
    violated = [row for row in results if row.get('any_supported_constraint_violated')]
    return {'model_calls': 0, 'sql_or_data_modified': False, 'completed_tasks_inspected': len(results),
        'models_inspected': sum(len(row['models']) for row in results),
        'model_status_counts': dict(Counter(model['status'] for row in results for model in row['models'])),
        'tasks_with_violations': len(violated),
        'official_wrong_with_violations': [row['task_id'] for row in violated if not row['official_correct']],
        'official_correct_with_violations': [row['task_id'] for row in violated if row['official_correct']],
        'guard_enabled': False,
        'scope': 'Post-hoc public requirement observations, not new scoring or a rescue claim. SQL NULL/collation semantics need validation before generic Python-contract enforcement.',
        'rows': results}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=resume.DEFAULT_OUTPUT.with_name('worklist_validation_unstarted_continuation_r2'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--closed-report', type=Path,
                        help='Use reconciled task-local summary provenance, not ambiguous retry directories.')
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline constraint audit forbids HTTP')):
        report = audit(args.run, closed_report=args.closed_report)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
