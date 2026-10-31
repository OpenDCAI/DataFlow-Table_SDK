"""Read-only public-source counterexamples; no reference answer or SQL repair."""

from pathlib import Path
from unittest.mock import patch

import duckdb

import prepare_worklist_validation as prep


def run():
    output = prep.ROOT / 'runs/spider33_20261026/f1_public_metric_counterexamples_r1.json'
    if output.exists():
        raise ValueError('Fresh diagnostic output required.')
    public = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples/f1001'
    provided = [public / 'models/stats/driver_pole_positions_by_season.sql',
                public / 'models/stats/finishes_by_constructor.sql']
    dbfile = public / 'f1.duckdb'
    before = prep.digest(dbfile)
    with duckdb.connect(str(dbfile), read_only=True, config={'threads': 1}) as db:
        pole = db.execute('SELECT sum(CASE WHEN r.grid=1 THEN 1 ELSE 0 END), '
            'sum(CASE WHEN q.position=1 THEN 1 ELSE 0 END) FROM stg_f1_dataset__results r '
            'LEFT JOIN stg_f1_dataset__qualifying q ON r.driver_id=q.driver_id AND r.race_id=q.race_id').fetchone()
        nulls = db.execute('SELECT count(*),count(position),count(position_order),'
            'sum(CASE WHEN position IS NULL AND position_order IS NOT NULL THEN 1 ELSE 0 END) '
            'FROM stg_f1_dataset__results').fetchone()
        flags = db.execute('SELECT position_desc,count(*) FROM stg_f1_dataset__results '
                           'GROUP BY 1 ORDER BY count(*) DESC').fetchall()
        duplicates = db.execute('SELECT count(*) FROM (SELECT driver_id,race_id FROM '
            'stg_f1_dataset__qualifying GROUP BY 1,2 HAVING count(*)>1) d').fetchone()[0]
    if prep.digest(dbfile) != before:
        raise ValueError('Original public database changed.')
    report = {'model_calls': 0, 'scorer_inputs_read': False, 'source_database_unchanged': True,
        'source_database_sha256': before,
        'provided_implementation_provenance': {str(file.relative_to(prep.ROOT)): prep.digest(file) for file in provided},
        'pole_grid1_result_rows': pole[0], 'qualifying_position1_matched_result_rows': pole[1],
        'result_rows': nulls[0], 'nonnull_position_rows': nulls[1], 'nonnull_position_order_rows': nulls[2],
        'null_position_with_available_order': nulls[3], 'status_value_counts': flags,
        'duplicate_qualifying_driver_race_keys': duplicates,
        'scope': 'Different public metric constructions are not interchangeable. Supplied sibling SQL '
            'uses grid for poles and position_order for finish bins; generated target used qualifying.position '
            'and results.position. This is a semantic hypothesis, not a repaired or newly scored result.'}
    prep.write(output, report)
    print(__import__('json').dumps(report))


if __name__ == '__main__':
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')):
        run()
