import duckdb

from replay_project_sql_candidates import same_outputs


def test_baseline_equivalence_requires_full_multisets_including_nulls_and_duplicates(tmp_path):
    original = tmp_path / "original's.duckdb"
    candidate = tmp_path / 'candidate.duckdb'
    with duckdb.connect(str(original)) as db:
        db.execute('create table output as select * from (values (1, NULL), (1, NULL), (2, 3)) t(a,b)')
    with duckdb.connect(str(candidate)) as db:
        db.execute('create table output as select * from (values (1, NULL), (2, 3), (1, NULL)) t(a,b)')
    assert same_outputs(candidate, original, ['models/output.sql'])['verified']
    with duckdb.connect(str(candidate)) as db:
        db.execute('create or replace table output as select * from (values (1, NULL), (2, 3)) t(a,b)')
    report = same_outputs(candidate, original, ['models/output.sql'])
    assert not report['verified'] and report['rows'][0]['different_rows'] == 1
