"""Zero-model checks of documented equations on immutable saved submissions."""

import hashlib
import json
from pathlib import Path
import sys

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from tableflow.extraction.core.metric_equations import documented_row_equations, inspect_documented_metrics


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def main():
    source = ROOT / 'runs/spider33_20261025/documentation_reference_audit_r1.json'
    output = source.with_name('saved_metric_equations_r1.json')
    if output.exists():
        raise ValueError('Existing observations must not be overwritten.')
    audits = json.loads(source.read_text(encoding='utf-8'))
    report = {'kind': 'saved_result_documented_equation_audit_not_fresh_accuracy',
              'model_calls': 0, 'api_cost_usd': 0, 'runs': {}}
    for run, audit in audits.items():
        selected = {}
        for row in audit['rows']:
            arm = 'formal'
            if '/trials/' in row['request_path'].replace('\\', '/'):
                arm = row['request_path'].replace('\\', '/').split('/trials/')[1].split('/')[0]
            selected[(arm, row['task_id'], row['model_path'])] = row
        rows = []
        for (arm, task, model), row in selected.items():
            file = ROOT / row['request_path']
            context = json.loads(json.loads(file.read_text(encoding='utf-8'))['semantic_context'])
            context['referenced_documentation'] = row['rebuilt']
            documentation = json.dumps(context)
            rules = documented_row_equations(documentation)
            if not rules:
                continue
            item = {'task_id': task, 'arm': arm, 'model_path': model,
                    'equations': rules, 'status': 'unverified'}
            databases = list((file.parent.parent.parent / 'submission' / task).glob('*.duckdb'))
            if len(databases) != 1:
                item['reason'] = 'No unique saved candidate database.'
                rows.append(item)
                continue
            database = databases[0]
            before = hashlib.sha256(database.read_bytes()).hexdigest()
            connection = duckdb.connect(str(database), read_only=True, config={'threads': 1})
            try:
                matches = connection.execute(
                    'select table_schema, table_name from information_schema.tables '
                    'where lower(table_name) = lower(?)', [Path(model).stem]).fetchall()
                if len(matches) != 1:
                    item['reason'] = 'No unique output relation; no alias guessed.'
                else:
                    relation = '.'.join(quote(value) for value in matches[0])
                    item['candidate_relation_rows'] = connection.execute('select count(*) from ' + relation).fetchone()[0]
                    frame = connection.execute('select * from ' + relation + ' limit 10000').fetchdf()
                    item['observation'] = inspect_documented_metrics(frame, documentation)
                    item['status'] = 'observed'
            finally:
                connection.close()
            item['database_sha256'] = before
            item['candidate_unchanged'] = hashlib.sha256(database.read_bytes()).hexdigest() == before
            if not item['candidate_unchanged']:
                raise ValueError('Read-only audit changed a candidate.')
            rows.append(item)
        report['runs'][run] = {'model_contexts_examined': len(selected), 'rows': rows}
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
