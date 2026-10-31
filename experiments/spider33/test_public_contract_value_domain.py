import duckdb

from replay_public_contract_value_domain import compare_relation


def contract(column='id', *, not_null=True, unique=True):
    return {'required_columns': [column], 'not_null': [column] if not_null else [],
            'unique': [[column]] if unique else [], 'minimum_rows': 0}


def test_ordinary_nullable_unique_values_agree_without_data_cleanup():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result(id INTEGER)')
        database.execute('INSERT INTO result VALUES (1),(1),(NULL)')
        result = compare_relation(database, 'main', 'result', contract())
        assert result['status'] == 'agreed'
        assert result['native_status'] == result['python_status'] == 'violated'
        assert database.execute('SELECT COUNT(*) FROM result').fetchone()[0] == 3


def test_nan_difference_is_detected_not_mistaken_for_sql_null():
    with duckdb.connect() as database:
        database.execute("CREATE TABLE result AS SELECT 'NaN'::DOUBLE AS id")
        result = compare_relation(database, 'main', 'result', contract(unique=False))
        assert result['status'] == 'semantics_disagreed'
        assert result['native_status'] == 'passed' and result['python_status'] == 'violated'


def test_sql_identifier_case_is_not_silently_normalized_in_python_results():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result AS SELECT 1 AS ID')
        result = compare_relation(database, 'main', 'result', contract())
        assert result['status'] == 'semantics_disagreed'
        assert result['python_violations'] == [{'kind': 'missing_columns', 'columns': ['id']}]
        report = compare_relation(database, 'main', 'result', {**contract(), 'case_sensitive_columns': False})
        assert report['status'] == 'agreed' and report['python_status'] == 'passed'


def test_row_budget_abstains_instead_of_certifying_a_preview():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result AS SELECT range AS id FROM range(3)')
        result = compare_relation(database, 'main', 'result', contract(), maximum_rows=2)
        assert result['status'] == 'unverified_row_budget'
        assert 'python_status' not in result
