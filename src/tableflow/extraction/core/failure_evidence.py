"""Bounded phase observations for callers repairing a failed extraction."""

from collections.abc import Mapping
import hashlib


def phase_observation(result):
    sql = result.get('last_sql')
    sql = sql if isinstance(sql, str) else ''
    observed = None
    for row in reversed(result.get('sql_history') or []):
        if (isinstance(row, Mapping) and row.get('sql') == sql and row.get('success') is True
                and type(row.get('row_count')) is int and row['row_count'] >= 0):
            observed = {'row_count': row['row_count'], 'source': 'successful_sql_history'}
            break
    data = result.get('query_result_data')
    if (observed is None and result.get('success') is True
            and isinstance(data, Mapping) and type(data.get('row_count')) is int
            and data['row_count'] >= 0 and isinstance(data.get('data'), list)
            and len(data['data']) == data['row_count'] and isinstance(data.get('columns'), list)):
        observed = {'row_count': data['row_count'], 'source': 'complete_query_result'}
    status = ('executed_empty' if observed['row_count'] == 0 else 'executed_nonempty') if observed else 'unverified'
    error = result.get('error')
    error = error if isinstance(error, str) else ''
    return {'phase_reported_success': result.get('success') is True, 'execution_observation': status,
            'observed_result': observed, 'sql_sha256': hashlib.sha256(sql.encode()).hexdigest() if sql else None,
            'error_preview': error[:600], 'error_preview_truncated': len(error) > 600}


def extraction_failure_evidence(selected, *, fast_result=None, repair_result=None, maximum_sql_characters=12000):
    if type(maximum_sql_characters) is not int or not 1 <= maximum_sql_characters <= 32000:
        raise ValueError('A bounded SQL evidence limit is required.')
    if selected.get('success') is not False:
        return None
    phases = {name: phase_observation(result) for name, result in (
        ('fast', fast_result), ('repair', repair_result)) if isinstance(result, Mapping) and result}
    sql = selected.get('last_sql')
    sql = sql if isinstance(sql, str) else ''
    complete = bool(sql) and len(sql) <= maximum_sql_characters
    report = {'status': 'extraction_failed', 'phases': phases,
        'selected_sql_sha256': hashlib.sha256(sql.encode()).hexdigest() if sql else None,
        'selected_sql_characters': len(sql), 'selected_sql_included': complete,
        'model_calls': 0, 'data_modified': False, 'accepted_for_delivery': False,
        'instruction': 'Distinguish SQL execution from the requested business population. An executed empty '
            'result is not a syntax error or proof of correctness. Check declared entity/time coverage, '
            'join roles and filters against source evidence; do not change joins, drop filters or fill rows '
            'merely to obtain a nonempty table. Missing execution evidence means unverified, not zero rows. '
            'Repair only within the existing request budget; this packet grants no new model calls.'}
    if complete:
        report['selected_sql'] = sql
    return report
