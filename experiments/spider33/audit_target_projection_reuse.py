"""Observe later projection-only reuse of newly exposed target-shaped relations."""

import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

import sqlglot
from sqlglot import exp

from audit_captured_dependency_completeness import verified_capture
import prepare_worklist_validation as prep
from summarize_worklist_continuation import valid_completed_outcome


def projection_source(sql):
    try:
        queries = sqlglot.parse(sql, read='duckdb')
    except sqlglot.errors.SqlglotError:
        return None
    if len(queries) != 1 or not isinstance(queries[0], exp.Select):
        return None
    tree = queries[0]
    if any(tree.args.get(key) for key in ('joins', 'where', 'group', 'having', 'qualify',
                                         'distinct', 'limit', 'offset', 'with_')):
        return None
    tables = list(tree.find_all(exp.Table))
    if len(tables) != 1 or not isinstance(tables[0].this, exp.Identifier):
        return None
    if not tree.expressions:
        return None
    for item in tree.expressions:
        if isinstance(item, exp.Alias):
            item = item.this
        if not isinstance(item, (exp.Column, exp.Star)):
            return None
        if isinstance(item, exp.Column) and item.is_star and any(item.this.args.values()):
            return None
        if isinstance(item, exp.Star) and any(item.args.values()):
            return None
    return tables[0].name


def audit(report_path):
    closed = prep.read(report_path)
    observations, counts = [], Counter()
    for job in closed['jobs']:
        if not job.get('summary_path'):
            continue
        _, summary = verified_capture(job)
        calls = summary['record'].get('metadata', {}).get('extraction_module_calls', [])
        if not calls:
            continue
        initial_aliases = {row['alias'].casefold() for row in calls[0].get('source_bridge', [])}
        previous = {}
        for index, call in enumerate(calls):
            model_path = str(call.get('model_path') or '').replace('\\', '/')
            target = Path(model_path).stem.casefold()
            source = projection_source(call.get('last_sql') or '')
            earlier = previous.get(model_path)
            aliases = {row['alias'].casefold() for row in call.get('source_bridge', [])}
            if (earlier and source and source.casefold() == target and target in aliases
                    and target not in initial_aliases):
                valid = valid_completed_outcome(job)
                observations.append({'task_id': job['task_id'], 'model_path': model_path,
                    'module_call_index': index + 1, 'previous_call_index': earlier['index'],
                    'source_alias': source, 'call_success': call.get('success'),
                    'request_changed': earlier['request_sha256'] != (call.get('module_request') or {}).get('sha256'),
                    'official_outcome': ('correct' if job.get('score') else 'incorrect') if valid else 'unscored',
                    'summary_sha256': job['summary_sha256']})
            if call.get('success'):
                previous[model_path] = {'index': index + 1,
                    'request_sha256': (call.get('module_request') or {}).get('sha256')}
            counts['module_calls_inspected'] += 1
    return {'model_calls': 0, 'scorer_calls': 0, 'source_report_sha256': prep.digest(report_path),
        'counts': dict(counts), 'projection_reuse_events': len(observations),
        'tasks_with_projection_reuse': len({row['task_id'] for row in observations}),
        'task_outcomes': dict(Counter({row['task_id']: row['official_outcome'] for row in observations}.values())),
        'observations': observations,
        'scope': 'Conservative direct-projection pattern, not proof of equal data or an incorrect query. '
            'Newly observed aliases may have other provenance. Does not reconstruct all mutable states, '
            'forbid legitimate artifact reuse, rescore tasks, or prove a causal failure mechanism.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids HTTP')):
        report = audit(args.report)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'observations'}))
