"""Real public-data input exposure probe, not a generated/scored task answer."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Fresh owned probe directory required.')
    output.mkdir(parents=True)
    from extraction.spider2_dbt.module_adapter import export_sources, candidate_input_plans
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    from tableflow.extraction import prepare_input_catalog, inline_logical_inputs
    from tableflow.extraction.core.native_engine import execute_native_sql

    saved = ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1/pilot/tickit002__enhanced/trial/module-artifacts/module-requests'
    packet_file = next(saved.glob('0001-*.json'))
    packet = json.loads(packet_file.read_text(encoding='utf-8'))
    context = json.loads(packet['semantic_context'])
    proposal = context['untrusted_sql_proposal']
    workspace = ROOT / 'external/spider2-upstream/spider2-dbt/examples/tickit002'
    started = time.monotonic()
    report = {'model_calls': 0, 'model_api_cost_usd': 0, 'official_score': None,
        'diagnostic_only': True, 'gold_or_scoring_metadata_read': False,
        'downstream_caller_sql_executed': False, 'transient_input_files_retained': False,
        'actual_old_entry_packet_sha256': hashlib.sha256(packet_file.read_bytes()).hexdigest()}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            tempfile.TemporaryDirectory(prefix='owned-catalog-probe-', dir=output) as folder:
        cache = Path(folder).resolve()
        assert cache.is_relative_to(output)
        specs, bindings, bridge = export_sources(workspace, cache / 'sources')
        dependencies = logical_dependency_context(workspace, proposal, bindings, cli_vars={})
        plan = build_public_input_plan(proposal, bindings, dependencies)
        if plan['status'] != 'ready':
            raise ValueError('Original public input plan is unsupported: ' + plan['reason'])
        tasks = map(json.loads, (workspace.parent / 'spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())
        instruction = next(row['instruction'] for row in tasks if row['instance_id'] == 'tickit002')
        definitions, candidates, skips = candidate_input_plans(workspace,
            instruction + ' fct_listings ' + ' '.join(packet['required_columns'] or []),
            bindings, plan, model_name='fct_listings', cli_vars={})
        prepared = prepare_input_catalog(specs, definitions, plan['requested_inputs'], candidate_inputs=candidates,
            cache_directory=cache / 'inputs')
        if prepared['status'] != 'prepared':
            raise ValueError('Preparation failed: ' + prepared['reason'])
        report.update(primary_names=plan['requested_inputs'], candidate_translation_skips=skips,
            input_catalog=prepared['input_catalog'],
            visible_names=[row['name'] for row in prepared['preferred_datasources']],
            input_evidence=prepared['evidence'], source_bridge=bridge, equivalence_checks=[])
        for name in prepared['input_catalog']['selected_candidates']:
            query = 'SELECT * FROM "' + name.replace('"', '""') + '"'
            native = execute_native_sql(prepared['preferred_datasources'], query)
            expanded = execute_native_sql(specs, inline_logical_inputs(query, prepared['prepared_definitions']))
            with duckdb.connect(config={'threads': '1'}) as db:
                db.register('prepared', native)
                db.register('expanded', expanded)
                differences = db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL SELECT * FROM '
                    'expanded) UNION ALL (SELECT * FROM expanded EXCEPT ALL SELECT * FROM prepared)) d').fetchone()[0]
            report['equivalence_checks'].append({'input': name, 'rows': len(native), 'bag_mismatches': differences})
    report.update(elapsed_seconds=time.monotonic() - started,
        public_core_source_sha256=hashlib.sha256((ROOT / 'src/tableflow/extraction/core/input_catalog.py').read_bytes()).hexdigest())
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('model_calls', 'official_score', 'visible_names',
        'equivalence_checks', 'elapsed_seconds')}))


if __name__ == '__main__':
    main()
