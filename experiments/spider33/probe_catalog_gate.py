"""Explain an optional-input preflight failure with no model/network calls."""

import argparse
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import diagnose_four_calls as helpers


ROOT = helpers.ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--smoke-row-limit', type=int, choices=[1],
                        help='Bound only the synthetic smoke definition, never a real task input or answer.')
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use fresh workspace evidence, never overwrite.')
    output.mkdir(parents=True)
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
    journal = helpers.load('gate_probe_isolation', helpers.SCRIPTS / 'run_extraction_baseline.py')
    journal.activate_source_root(str(args.source_root.resolve()))
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, export_sources
    from tableflow.extraction import prepare_input_catalog
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    task = next(task for task in load_tasks(root / 'examples/spider2-dbt.jsonl') if task.instance_id == args.task_id)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline probe forbids network')):
        with tempfile.TemporaryDirectory(prefix='owned-input-probe-', dir=output) as folder:
            directory = Path(folder).resolve()
            assert directory.is_relative_to(output)
            workspace = materialize_public_workspace(task, spider2_dbt_root=root, workspace=directory / 'project')
            prepare_module_workspace(workspace)
            specs, bindings, evidence = export_sources(workspace, directory / 'cache')
            available = [spec for spec, row in zip(specs, evidence) if row['rows'] > 0] or specs
            alias = '__tf_public_input_probe'
            while alias in bindings:
                alias += '_'
            alternative = alias + '_alternative'
            while alternative in bindings:
                alternative += '_'
            sql = 'SELECT * FROM "' + available[0]['name'].replace('"', '""') + '"'
            if args.smoke_row_limit:
                sql += ' LIMIT 1'
            prepared = prepare_input_catalog(specs, [{'name': alias, 'sql': sql},
                {'name': alternative, 'sql': sql}], [alias], candidate_inputs=[alternative],
                cache_directory=directory / 'logical_probe')
            report = {'model_calls': 0, 'network_calls': 0, 'task_id': task.instance_id,
                'gold_or_scoring_metadata_read': False, 'source_root': str(args.source_root.resolve()),
                'chosen_physical_input': available[0]['name'],
                'synthetic_definition_sql': sql, 'smoke_row_limit': args.smoke_row_limit,
                'source_rows': next(row['rows'] for row in evidence if row['alias'] == available[0]['name']),
                'preparation_status': prepared['status'], 'reason': prepared['reason'],
                'input_catalog': prepared['input_catalog'], 'evidence': prepared['evidence'],
                'scope': 'Reproduce offline preparation only; no score, paid retry or candidate answer.'}
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
