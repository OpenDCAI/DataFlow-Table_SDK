"""Public output requirements on the closed pair; never a replacement scorer."""

import argparse
import json
from pathlib import Path
import re
import threading
from unittest.mock import patch

import duckdb

import audit_public_output_constraints as audit
import launch_public_contract_pair as launch
import prepare_worklist_validation as prep
from extraction.spider2_dbt.module_adapter import model_contract
from public_model_worklist import worklist
from public_output_test_contract import derive_output_contract


def observe(output):
    if not (output / 'terminal_accounting_audit.json').exists():
        raise ValueError('Wait for supervisor closure before opening submitted databases.')
    task_id = prep.read(output / 'paid_authorization.json')['task_id']
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', task_id):
        raise ValueError('A literal recorded task identity is required.')
    public = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task_id
    planned = worklist(public)
    rows = []
    for arm in launch.prepared.ARMS:
        trial = output / 'trials' / arm
        files = list((trial / 'submission' / task_id).rglob('*.duckdb'))
        row = {'arm': arm, 'models': [], 'data_modified': False}
        if len(files) != 1:
            rows.append({**row, 'status': 'unverified_submission'})
            continue
        before = prep.digest(files[0])
        with duckdb.connect(str(files[0]), read_only=True, config={'threads': 1}) as database:
            relations = database.execute('SELECT table_schema,table_name FROM information_schema.tables').fetchall()
            for model in planned['models']:
                path = public / model['suggested_path']
                contract = derive_output_contract(model_contract(public, path))['output_contract']
                matches = [item for item in relations if item[1].casefold() == model['name'].casefold()]
                item = {'name': model['name'], 'declared_contract': contract}
                if len(matches) != 1:
                    row['models'].append({**item, 'status': 'unverified_relation'})
                    continue
                schema, name = matches[0]
                timer = threading.Timer(5, database.interrupt)
                timer.start()
                try:
                    item.update(audit.check_relation(database, schema, name, contract))
                    item['row_count'] = database.execute('SELECT COUNT(*) FROM '
                        + audit.quote(schema) + '.' + audit.quote(name)).fetchone()[0]
                except duckdb.Error as error:
                    item.update(status='unverified_query', error_type=type(error).__name__)
                finally:
                    timer.cancel()
                    timer.join()
                row['models'].append(item)
        if prep.digest(files[0]) != before:
            raise ValueError('Read-only observation unexpectedly changed a candidate database.')
        rows.append({**row, 'status': 'observed', 'submission_sha256': before})
    return {'task_id': task_id, 'model_calls': 0, 'scoring_metadata_used_for_requirement_derivation': False,
            'new_official_scoring': False, 'rows': rows,
            'scope': 'Structural requirements and row counts only, not semantic correctness or rescued-task claims.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=launch.OUTPUT)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline output audit forbids HTTP')):
        report = observe(args.run)
    prep.write(args.output, report)
    print(json.dumps(report))
