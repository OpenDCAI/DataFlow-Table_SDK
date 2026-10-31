"""One failed-case investigation, not a task-specific production SQL repair."""

import argparse
from pathlib import Path

import duckdb

import prepare_worklist_validation as prep

ROOT = prep.ROOT
TRIAL = ROOT / 'runs/spider33_20261025/worklist_validation_unstarted_continuation_r2/paid_controller/pendo001__enhanced/trial'


def audit():
    files = list((TRIAL / 'submission/pendo001').glob('*.duckdb'))
    if len(files) != 1:
        raise ValueError('One immutable completed candidate required.')
    queries = {
        'guide_history': 'SELECT COUNT(*) AS rows, COUNT(DISTINCT id) AS distinct_ids FROM guide_history',
        'application_history': 'SELECT COUNT(*) AS rows, COUNT(DISTINCT id) AS distinct_ids FROM application_history',
        'raw_history_join': 'SELECT COUNT(*) AS rows, COUNT(DISTINCT g.id) AS distinct_guide_ids FROM guide_history g LEFT JOIN application_history a ON g.app_id=a.id',
        'submitted_guide': 'SELECT COUNT(*) AS rows, COUNT(DISTINCT guide_id) AS distinct_guide_ids FROM pendo__guide',
    }
    observations = {}
    with duckdb.connect(str(files[0]), read_only=True, config={'threads': 1}) as database:
        for name, sql in queries.items():
            cursor = database.execute(sql)
            observations[name] = dict(zip([column[0] for column in cursor.description], cursor.fetchone()))
    summary = prep.read(TRIAL / 'summary.json')
    call = next(row for row in summary['record']['metadata']['extraction_module_calls']
                if Path(row['model_path'].replace('\\', '/')).stem == 'pendo__guide')
    return {'model_calls': 0, 'data_modified': False, 'queries': queries, 'observations': observations,
        'submitted_sql_sha256': __import__('hashlib').sha256(call['last_sql'].encode()).hexdigest(),
        'original_summary_sha256': prep.digest(TRIAL / 'summary.json'),
        'scope': 'Public raw-history multiplicity is consistent with the submitted duplicate-key defect; not an official new score or proof of the correct history-selection rule.',
        'repair_safety': 'Use declared entity grain and source-supported version semantics; do not blindly DISTINCT, choose arbitrary MAX values, or alter rows to pass a key test.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = audit()
    prep.write(args.output, report)
    print(__import__('json').dumps(report))
