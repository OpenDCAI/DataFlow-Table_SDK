"""Probe saved SQL regex semantics on public input, without regenerating answers."""

import argparse
import hashlib
import json
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp


ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def stats(connection, table, column, pattern, replacement):
    def quote(name):
        return '"' + name.replace('"', '""') + '"'
    field = quote(column)
    sql = f'''SELECT COUNT(*), COUNT({field}),
        COUNT(*) FILTER (WHERE regexp_matches({field}, ?)),
        COUNT(*) FILTER (WHERE regexp_replace({field}, ?, ?) IS DISTINCT FROM {field})
        FROM {quote(table)}'''
    rows, nonnull, matched, changed = connection.execute(sql, [pattern, pattern, replacement]).fetchone()
    return {'rows': rows, 'non_null_rows': nonnull, 'pattern_matches': matched, 'values_changed': changed}


def main(output):
    if output.exists():
        raise ValueError('Fresh diagnostic output required')
    source = ROOT / 'runs/spider33_20261027/ordering_fixed62_infra_once_r1/combined_report.json'
    job = next(row for row in read(source)['jobs'] if row['task_id'] == 'movie_recomm001')
    trial = Path(job['segment']) / 'paid_controller' / job['id'] / 'trial'
    if sha(trial / 'summary.json') != job['summary_sha256']:
        raise ValueError('Saved summary changed')
    calls = read(trial / 'summary.json')['record']['metadata']['extraction_module_calls']
    call = calls[-1]
    sql = call['last_sql']
    statements = sqlglot.parse(sql, read='duckdb')
    if len(statements) != 1:
        raise ValueError('One captured query required')
    nodes = list(statements[0].find_all(exp.RegexpReplace))
    if len(nodes) != 1 or not isinstance(nodes[0].expression, exp.Literal) or not nodes[0].expression.is_string:
        raise ValueError('Expected one literal pattern')
    node = nodes[0]
    span = node.expression.meta
    literal = sql[span['start']:span['end'] + 1]
    packet = trial / 'module-artifacts' / call['module_request']['snapshot_path']
    if sha(packet) != call['module_request']['sha256']:
        raise ValueError('Captured module input changed')
    database = ROOT / 'external/spider2-upstream/spider2-dbt/examples/movie_recomm001/movie_recomm.duckdb'
    inputs = read(trial / 'trial_config.json')['public_input_hashes']
    original_hash = sha(database)
    if inputs.get(database.name) != original_hash:
        raise ValueError('Original public database changed')
    with duckdb.connect(str(database), read_only=True, config={'threads': 1, 'memory_limit': '512MB'}) as connection:
        # Decode the exact saved SQL literal in DuckDB rather than guessing its
        # value from Python/JSON escaping conventions.
        pattern = connection.execute('SELECT ' + literal).fetchone()[0]
        replacement = node.args['replacement'].this
        unescaped = pattern.replace('\\\\', '\\')
        original = stats(connection, 'movielens_movies', 'title', pattern, replacement)
        diagnostic = stats(connection, 'movielens_movies', 'title', unescaped, replacement)
    if sha(database) != original_hash:
        raise ValueError('Read-only probe changed source bytes')
    report = {'real_model_calls': 0, 'api_cost_usd': 0, 'task_id': job['task_id'],
              'canonical_summary_sha256': job['summary_sha256'], 'module_packet_sha256': sha(packet),
              'public_database_sha256': original_hash, 'saved_sql_sha256': hashlib.sha256(sql.encode()).hexdigest(),
              'saved_pattern_literal': literal, 'duckdb_decoded_pattern': pattern,
              'original_pattern_stats': original, 'one_level_escape_reduction_pattern': unescaped,
              'one_level_escape_reduction_stats': diagnostic, 'official_scores_changed': False,
              'candidate_sql_or_database_changed': False,
              'scope': 'Public-source regex-expression probe, not complete-query or official correctness validation. Escape reduction is a diagnostic counterfactual, not an automatic SQL rewrite.'}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    main(args.output.resolve())
