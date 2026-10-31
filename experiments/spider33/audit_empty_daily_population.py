"""Counts-only source evidence for one daily-population failure, not a repair."""

import argparse
import json
from pathlib import Path

import duckdb

import launch_public_contract_pair as launch
import prepare_worklist_validation as prep
from extraction.spider2_dbt.module_adapter import model_contract


def audit():
    project = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / launch.prepared.TASK
    config = prep.read(launch.OUTPUT / 'trials/on/trial_config.json')
    databases = list(project.glob('*.duckdb'))
    if len(databases) != 1:
        raise ValueError('One original public database required.')
    source = databases[0]
    original = prep.digest(source)
    if original != config['public_input_hashes'][source.name]:
        raise ValueError('Public source differs from the actual trial input lock.')
    queries = {
        'events': 'SELECT COUNT(*) AS rows,COUNT(DISTINCT page_id) AS distinct_page_ids FROM page_event',
        'history': 'SELECT COUNT(*) AS rows,COUNT(DISTINCT id) AS distinct_page_ids FROM page_history',
        **{key + '_join': 'SELECT COUNT(*) AS rows,COUNT(DISTINCT pe.page_id) AS matched_event_page_ids '
            'FROM page_event pe JOIN page_history ph ON pe.page_id=ph."' + key + '"'
           for key in ('id', 'root_version_id', 'stable_version_id')}}
    counts = {}
    with duckdb.connect(str(source), read_only=True, config={'threads': 1}) as database:
        for name, sql in queries.items():
            cursor = database.execute(sql)
            counts[name] = dict(zip([item[0] for item in cursor.description], cursor.fetchone()))
    if prep.digest(source) != original:
        raise ValueError('Source unexpectedly changed during read-only profiling.')
    contract = model_contract(project, project / 'models/pendo__page_daily_metrics.sql')
    return {'model_calls': 0, 'official_scoring_calls': 0, 'data_modified': False,
        'public_database_sha256': original, 'queries': queries, 'counts': counts,
        'public_model_description': contract['description'],
        'public_declared_upstream_names': contract.get('ref') or contract.get('refs') or [],
        'scope': 'No matching event/history IDs were observed. This is not a license to invent an ID map '
            'or substitute join keys. The requested entity/date universe must be checked independently; '
            'empty event joins do not prove an empty requested daily table is correct.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = audit()
    prep.write(args.output, report)
    print(json.dumps(report))
