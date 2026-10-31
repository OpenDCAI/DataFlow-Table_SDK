"""Audit captured module-final SQL for omitted SEMI/ANTI execution dependencies."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


ROOT = Path(__file__).resolve().parents[2]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(report_path):
    report = json.loads(report_path.read_text(encoding='utf-8'))
    counts, findings = Counter(), []
    for job in report['jobs']:
        if not job.get('summary_path'):
            counts['jobs_without_summary'] += 1
            continue
        path = (ROOT / job['summary_path']).resolve()
        if not path.is_relative_to(ROOT / 'runs') or digest(path) != job['summary_sha256']:
            raise ValueError('Immutable owned summary hash required.')
        summary = json.loads(path.read_text(encoding='utf-8'))
        if summary['task_id'] != job['task_id']:
            raise ValueError('Summary identity mismatch.')
        counts['verified_summaries'] += 1
        for call in summary.get('record', {}).get('metadata', {}).get('extraction_module_calls', []):
            counts['module_calls'] += 1
            sql = call.get('last_sql')
            if not sql:
                counts['module_calls_without_final_sql'] += 1
                continue
            counts['module_final_sql'] += 1
            try:
                scopes = list(traverse_scope(sqlglot.parse_one(sql, read='duckdb')))
                omitted = set()
                for scope in scopes:
                    selected = set(scope.selected_sources)
                    for alias, _ in scope.references:
                        source = scope.sources.get(alias)
                        if alias not in selected and isinstance(source, exp.Table):
                            omitted.add(source.sql(dialect='duckdb'))
            except sqlglot.errors.SqlglotError:
                counts['unparsed_sql'] += 1
                continue
            if omitted:
                findings.append({'task_id': job['task_id'], 'model_path': call.get('model_path'),
                    'sql_sha256': hashlib.sha256(sql.encode()).hexdigest(),
                    'omitted_physical_operands': sorted(omitted),
                    'summary_sha256': digest(path)})
    return {'model_calls': 0, 'official_scoring_calls': 0, 'source_report_sha256': digest(report_path),
            'counts': dict(counts), 'affected_final_sql': len(findings), 'findings': findings,
            'scope': 'Captured final SQL only; intermediate attempts may be absent. Dependency diagnosis '
                     'does not prove successful execution, changed task correctness, or a cohort gain.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.report)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))
