"""Offline case-level error audit. Reference data is never sent to an agent."""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path
from unittest.mock import patch
import zipfile

import pandas as pd
import duckdb
import sqlglot
from sqlglot import exp

from tableflow.extraction.core.native_engine import execute_native_sql, load_native_tables
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def cell(value):
    if value is None or (not isinstance(value, (list, dict)) and pd.isna(value)):
        return None
    return value.item() if hasattr(value, 'item') else value


def rows(frame) -> list[dict]:
    return [{str(key): cell(value) for key, value in row.items()} for row in frame.to_dict('records')]


def numeric_normalized_match(actual: list[dict], expected: list[dict], columns: list[str]) -> bool:
    def normalized(source):
        result = []
        for row in source:
            values = []
            for key in columns:
                value = cell(row.get(key))
                text = str(value if value is not None else '').strip().lower()
                try:
                    number = Decimal(text)
                    values.append(('number', str(number.normalize())) if number.is_finite() else ('text', text))
                except InvalidOperation:
                    values.append(('text', text))
            result.append(tuple(values))
        return Counter(result)
    return normalized(actual) == normalized(expected)


def reference_reconstruction(case: dict, variant: Path, required: list[str]) -> dict:
    if case['level'] == 'l0':
        specs = build_datasource_specs(case)
        frame = execute_native_sql(specs, case['gold_sql'])
    else:
        dirty_path = variant / 'universe_b/manifest_dirty.json'
        manifest = json.loads(dirty_path.read_text(encoding='utf-8'))
        reference_case = {**case, 'manifest_dirty_path': str(dirty_path), 'use_manifest_registry': True}
        frames = load_native_tables(build_datasource_specs(reference_case))
        mappings = manifest.get('column_mapping_by_split', {}).get(case['level'], {})
        transforms = manifest.get('value_transforms_by_split', {}).get(case['level'], {})
        with duckdb.connect() as connection:
            for table, source in frames.items():
                mapping = mappings.get(table, {})
                expressions = []
                for canonical, physical in mapping.items():
                    quoted = '"' + str(physical).replace('"', '""') + '"'
                    transform = transforms.get(f'{table}.{canonical}', {})
                    inverse = transform.get('inverse_sql', '{col}')
                    # Numeric-looking padded IDs may already be inferred as
                    # integers by the datasource loader; regex needs text.
                    value = f'CAST({quoted} AS VARCHAR)' if 'regexp_' in inverse else quoted
                    expression = inverse.format(col=value)
                    alias = '"' + str(canonical).replace('"', '""') + '"'
                    expressions.append(f'{expression} AS {alias}')
                if expressions:
                    connection.register('_physical', source)
                    source = connection.execute('SELECT ' + ', '.join(expressions) + ' FROM _physical').fetchdf()
                    connection.unregister('_physical')
                connection.register(table, source)
            frame = connection.execute(case['gold_sql']).fetchdf()
    if len(frame.columns) == len(required):
        frame.columns = required
    return compare_result(rows(frame), case['gold_csv'], case['deliverable_spec'])


def source_identity_diagnostic(variant: Path, specs: list[dict], sql: str) -> dict:
    manifest = json.loads((variant / 'universe_b/manifest_dirty.json').read_text(encoding='utf-8'))
    registry = manifest.get('table_registry_by_split', {}).get('l3', {})
    reference = set()
    for spec in specs:
        config = spec.get('connection_config') or {}
        file = Path(config.get('file_path') or config.get('database_path') or '').name
        if any(info.get('file') == file and (
            spec.get('type') != 'sqlite' or info.get('table_name') == config.get('table_name')
        ) for info in registry.values()):
            reference.add(config.get('table_name') or spec.get('name'))
    tree = sqlglot.parse_one(sql, read='duckdb') if sql else None
    ctes = {node.alias.lower() for node in tree.find_all(exp.CTE)} if tree else set()
    selected = {node.name for node in tree.find_all(exp.Table) if node.name.lower() not in ctes} if tree else set()
    return {
        'reference_source_tables': sorted(reference), 'selected_tables': sorted(selected),
        'selected_non_reference_tables': sorted(name for name in selected
            if name.lower() not in {str(table).lower() for table in reference}),
        'note': 'Reference-only retrospective source identity, not information supplied to the agent.',
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--annotations', type=Path)
    parser.add_argument('--v1-source', type=Path)
    parser.add_argument('--scope-label', default='Measured development run')
    args = parser.parse_args()
    saved = list({row['task']: row for row in records(args.run / 'records.jsonl')}.values())
    annotations = json.loads(args.annotations.read_text(encoding='utf-8')) if args.annotations else {}
    v1_agent = None
    if args.v1_source:
        from inspect_extraction_prompts import load_module
        with zipfile.ZipFile(args.v1_source) as archive:
            previous = load_module('tableflow.extraction.agents._case_audit_v1',
                archive.read('extraction/agents/openai_sql_agent.py').decode('utf-8-sig'),
                'tableflow.extraction.agents')
            v1_agent = previous.OpenAISQLAgent(ExtractionConfig())
    result = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        for record in sorted(saved, key=lambda row: row['task']):
            variant = args.bench_root / record['case_id'] / 'variants/A'
            case = load_case(variant, record['level'])
            specs = build_datasource_specs(case)
            required = case['deliverable_spec'].get('required_columns') or []
            gold = list(csv.DictReader(io.StringIO(case['gold_csv'])))
            scored = compare_result(record.get('result_rows') or [], case['gold_csv'], case['deliverable_spec'])
            row = {
                'task': record['task'], 'level': record['level'], 'question': case['question'],
                'recorded_correct': record['correct'], 'rescored': scored,
                'gold_sql': case['gold_sql'], 'gold_rows': gold, 'required_columns': required,
                'generated_sql': record.get('generated_sql'), 'actual_rows': record.get('result_rows') or [],
                'error': record.get('error'), 'execution_success': record['execution_success'],
                'numeric_representation_only_match': numeric_normalized_match(record.get('result_rows') or [], gold, required),
                'hybrid_metrics': record.get('hybrid_metrics') or {},
            }
            if record.get('generated_sql'):
                try:
                    replay = rows(execute_native_sql(specs, record['generated_sql']))
                    row['replayed_score'] = compare_result(replay, case['gold_csv'], case['deliverable_spec'])
                    row['replayed_rows'] = replay
                    row['stored_rows_reproduced'] = numeric_normalized_match(
                        replay, record.get('result_rows') or [], required)
                except Exception as exc:
                    row['replay_error'] = f'{type(exc).__name__}: {exc}'
                    row['stored_rows_reproduced'] = False
            clean_case = load_case(variant, 'l0')
            clean_specs = build_datasource_specs(clean_case)
            clean_gold = execute_native_sql(clean_specs, case['gold_sql'])
            # Reference SQL sometimes changes alias capitalization. Align its
            # known output columns by position for this reference-only check.
            if len(clean_gold.columns) == len(required):
                clean_gold.columns = required
            row['gold_sql_reproduces_gold_csv'] = compare_result(rows(clean_gold), case['gold_csv'], case['deliverable_spec'])
            row['oracle_reconstruction_diagnostic'] = reference_reconstruction(case, variant, required)
            if record['level'] == 'l3':
                row['source_identity_diagnostic'] = source_identity_diagnostic(variant, specs, record.get('generated_sql') or '')
            if not record['correct']:
                if v1_agent:
                    row['reconstructed_v1_planning_evidence'] = v1_agent._planning_evidence(
                        CoreToolContext(question=case['question'], datasource_specs=specs, required_columns=required)
                    )
                frames = load_native_tables(specs)
                row['profiles'] = [{
                    'table': name, 'row_count': len(frame),
                    'columns': {str(col): {'dtype': str(frame[col].dtype),
                        'nulls': int(frame[col].isna().sum()), 'distinct': int(frame[col].nunique(dropna=False))}
                        for col in frame.columns},
                    'samples': rows(frame.head(3)),
                } for name, frame in frames.items()]
                dirty_path = variant / 'universe_b/manifest_dirty.json'
                if dirty_path.exists():
                    dirty = json.loads(dirty_path.read_text(encoding='utf-8'))
                    row['diagnosis_only_transform_metadata'] = {
                        key: dirty.get(key) for key in (
                            'table_registry_dirty', 'table_registry_by_split',
                            'column_mapping_by_split', 'value_transforms_by_split',
                        )
                    }
            if record['task'] in annotations:
                row['review'] = annotations[record['task']]
                if row['review'].get('diagnostic_sql'):
                    corrected = rows(execute_native_sql(specs, row['review']['diagnostic_sql']))
                    row['diagnostic_probe'] = {
                        'sql': row['review']['diagnostic_sql'], 'rows': corrected,
                        'score': compare_result(corrected, case['gold_csv'], case['deliverable_spec'])
                            if row['review'].get('diagnostic_kind', 'counterfactual') == 'counterfactual' else None,
                        'note': 'Retrospective reference-guided counterfactual/coverage check, not a product answer or model rerun.',
                    }
            result.append(row)
    report = {
        'model_calls': 0, 'tasks': len(result),
        'recorded_correct': sum(row['recorded_correct'] for row in result),
        'mismatches': sum(not row['recorded_correct'] for row in result),
        'stored_score_reproduced': all(row['recorded_correct'] == row['rescored']['match'] for row in result),
        'all_sql_results_reproduced': all(row.get('stored_rows_reproduced', False) for row in result),
        'all_replayed_scores_reproduced': all(row.get('replayed_score', {}).get('match') == row['recorded_correct']
                                             for row in result),
        'gold_csv_reproduced_count': sum(row['gold_sql_reproduces_gold_csv']['match'] for row in result),
        'oracle_reconstruction_match_count': sum(row['oracle_reconstruction_diagnostic']['match'] for row in result),
        'primary_review_categories': dict(Counter(row['review']['category'] for row in result
            if not row['recorded_correct'] and row.get('review'))),
        'unreviewed_failed_tasks': [row['task'] for row in result if not row['recorded_correct'] and not row.get('review')],
        'matching_reference_guided_counterfactuals': sum(
            bool((row.get('diagnostic_probe', {}).get('score') or {}).get('match')) for row in result),
        'correct_l3_tasks_using_non_reference_sources': [row['task'] for row in result if row['recorded_correct']
            and row.get('source_identity_diagnostic', {}).get('selected_non_reference_tables')],
        'failed_tasks_with_only_numeric_representation_mismatch': [row['task'] for row in result
            if not row['recorded_correct'] and row['numeric_representation_only_match']],
        'scope': args.scope_label + '. Dirty manifests are read only for retrospective diagnosis, never as product hints.',
        'cases': result,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'cases'}, indent=2))


if __name__ == '__main__':
    main()
