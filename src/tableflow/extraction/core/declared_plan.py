"""A zero-model candidate from a caller-supplied, bounded relational plan.

Compilation preserves the supplied plan; it never certifies its business
meaning, repairs expressions, chooses populations, or executes source data.
"""

import hashlib
import json

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .logical_inputs import _query, _stable_definition, inline_logical_inputs


def prepare_declared_candidate(sql, *, available_inputs, definitions=(), required_columns=(),
                               maximum_definitions=32):
    """Return an opt-in candidate, not an automatically accepted final answer.

    Only named local inputs, a single read-only query and stable definitions
    are supported. Unknown inputs, dynamic reads and incomplete contracts stay
    explicit failures. Star projections require execution-level column checks.
    """
    result = {'status': 'unsupported', 'model_calls': 0, 'data_queries': 0,
              'business_correctness_certified': False, 'sql': None}
    if not isinstance(sql, str):
        raise ValueError('Caller plan must be SQL text.')
    if (not isinstance(available_inputs, (list, tuple)) or not available_inputs
            or any(not isinstance(name, str) or not name for name in available_inputs)
            or len({name.casefold() for name in available_inputs}) != len(available_inputs)):
        raise ValueError('Declare unambiguous named available inputs.')
    if (not isinstance(required_columns, (list, tuple))
            or any(not isinstance(name, str) or not name for name in required_columns)):
        raise ValueError('Required output names must be explicit nonempty strings.')
    result['caller_plan_sha256'] = hashlib.sha256(sql.encode()).hexdigest()
    try:
        original, _ = _query(sql)
        _stable_definition(original)
        compiled = inline_logical_inputs(sql, definitions, maximum_definitions=maximum_definitions)
        tree, references = _query(compiled)
        unknown = set(references) - {name.casefold() for name in available_inputs}
        if unknown:
            return {**result, 'reason': 'unknown_inputs', 'unknown_inputs': sorted(unknown)}
        # No aliases, projections, DISTINCTs or filters are invented to pass.
        star = any(projection.is_star or isinstance(projection.this, exp.Star)
                   for projection in original.selects)
        missing = sorted(set(name.casefold() for name in required_columns)
                         - {name.casefold() for name in original.named_selects})
        if missing and not star:
            return {**result, 'reason': 'missing_explicit_outputs', 'missing_columns': missing}
        return {**result, 'status': 'candidate', 'reason': 'caller_plan_compiled_not_semantically_verified',
                'sql': compiled, 'sql_sha256': hashlib.sha256(compiled.encode()).hexdigest(),
                'input_aliases': sorted(references), 'required_columns': list(required_columns),
                'column_validation': 'requires_execution' if star else 'explicit_names_present',
                'output_names': list(original.named_selects),
                'scope': 'Alternative candidate only. Preserve caller provenance and compare with observed '
                         'execution/requirements. Do not assume the caller plan or a longer query is correct.'}
    except (ValueError, TypeError, KeyError, SqlglotError) as exc:
        return {**result, 'reason': type(exc).__name__, 'detail': str(exc)[:400]}


def candidate_execution_evidence(candidate, *, source_profiles, output_columns, output_row_count,
                                 output_dtypes=None, maximum_characters=6000):
    """Summarize existing runtime observations without executing or scanning.

    Source profiles can be existing CoreToolContext schema records. Only names,
    types and observed row counts are retained; data previews, labels and caller
    claims of correctness are not forwarded. Counts are never expected counts.
    """
    if candidate.get('status') != 'candidate':
        raise ValueError('Evidence must refer to a prepared declared candidate.')
    if type(output_row_count) is not int or output_row_count < 0:
        raise ValueError('Output row count must be an observed nonnegative integer.')
    if (not isinstance(output_columns, (list, tuple)) or any(not isinstance(c, str) for c in output_columns)
            or len(set(output_columns)) != len(output_columns)):
        raise ValueError('Output columns must be unambiguous observed names.')
    if type(maximum_characters) is not int or maximum_characters < 2:
        raise ValueError('Invalid evidence character budget.')
    profiles = {}
    for row in source_profiles:
        name = row.get('name')
        if isinstance(name, str):
            profiles.setdefault(name.casefold(), []).append(row)
    observed_inputs = []
    for name in candidate['input_aliases']:
        matches = profiles.get(name.casefold(), [])
        if len(matches) != 1:
            observed_inputs.append({'name': name, 'status': 'missing_or_ambiguous_observation'})
            continue
        profile = matches[0]
        columns = [{'name': column['name'], 'type': str(column.get('dtype') or 'unknown')}
                   for column in profile.get('columns', []) if isinstance(column, dict)
                   and isinstance(column.get('name'), str)]
        rows = profile.get('rows')
        observed_inputs.append({'name': name, 'columns': columns,
                                'observed_rows': rows if type(rows) is int and rows >= 0 else None})
    required = {name.casefold() for name in candidate['required_columns']}
    observed = {name.casefold() for name in output_columns}
    result = {'candidate_sql_sha256': candidate['sql_sha256'], 'inputs': observed_inputs,
        'observed_output_rows': output_row_count,
        'observed_output_columns': [{'name': name, 'type': str((output_dtypes or {}).get(name, 'unknown'))}
                                    for name in output_columns],
        'missing_explicit_output_columns': sorted(required - observed),
        'scope': 'Observed runtime schema/counts only, not expected outputs or proof of business correctness.',
        'model_calls': 0, 'additional_data_queries': 0}
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True)
    if len(encoded) > maximum_characters:
        return {'status': 'over_budget', 'candidate_sql_sha256': candidate['sql_sha256'],
                'required_characters': len(encoded), 'maximum_characters': maximum_characters,
                'model_calls': 0, 'additional_data_queries': 0,
                'scope': 'Complete evidence omitted, not silently clipped or certified.'}
    return {'status': 'observed', **result, 'encoded_characters': len(encoded)}


def try_declared_extraction(*, question, datasource_specs, sql, required_columns=(), semantic_context=''):
    """Explicit caller-plan route. Return (result-or-None, receipt) for fallback.

    Uses the same public SQL execution/readonly boundary as ordinary extraction,
    but does not invent aliases or call a model to improve an incomplete plan.
    The caller is responsible for any shared task timeout, as on normal SQL tools.
    """
    from .native_engine import _table_name_from_spec
    from ..tools.core_tools import CoreToolContext
    if any(str(spec.get('type', '')).lower() not in {'csv', 'parquet', 'sqlite'} for spec in datasource_specs):
        return None, {'status': 'unsupported_datasources', 'model_calls': 0}
    candidate = prepare_declared_candidate(sql,
        available_inputs=[_table_name_from_spec(spec) for spec in datasource_specs],
        required_columns=list(required_columns or []))
    receipt = {'status': candidate['status'], 'candidate': candidate, 'model_calls': 0}
    if candidate['status'] != 'candidate':
        return None, receipt
    context = CoreToolContext(question=question, datasource_specs=datasource_specs,
        required_columns=list(required_columns or []), semantic_context=semantic_context)
    # Keep the submitted SQL's actual column names. No result-only alias repair.
    context.resolved_tool_policy = 'declared_plan'
    context.execute_sql(candidate['sql'])
    observed = context.last_success
    if not observed:
        return None, {**receipt, 'status': 'execution_failed', 'error': context.last_error}
    evidence = candidate_execution_evidence(candidate, source_profiles=context.schema_context['tables'],
        output_columns=observed['columns'], output_row_count=observed['row_count'])
    missing = sorted({name.casefold() for name in required_columns or []}
                     - {name.casefold() for name in observed['columns']})
    if missing:
        return None, {**receipt, 'status': 'missing_explicit_outputs', 'missing_columns': missing,
                      'execution_evidence': evidence}
    result = {'success': True, 'last_sql': observed['sql'], 'final_answer': '', 'error': '',
        'query_result_data': {key: observed[key] for key in ('data', 'columns', 'row_count')},
        'resolved_tool_policy': 'declared_plan', 'sql_history': list(context.sql_history),
        'tool_call_history': list(context.tool_call_history), 'semantic_judge_history': [],
        'llm_usage_history': [], 'llm_input_tokens': 0, 'llm_output_tokens': 0, 'llm_total_tokens': 0,
        'cost': 0.0, 'declared_plan_attempt': {**receipt, 'status': 'executed', 'execution_evidence': evidence}}
    return result, result['declared_plan_attempt']
