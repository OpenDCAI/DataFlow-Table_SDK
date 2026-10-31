"""Execute saved repair SQL on verified public starting data, without models."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

from audit_repair_scope_bindings import text_parts


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def fingerprint(profiles):
    return {row['name']: {'rows': row['rows'],
            'columns': [(item['name'], item.get('dtype')) for item in row['columns']]}
            for row in profiles}


def main():
    from extraction.spider2_dbt.module_adapter import export_sources
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from tableflow.extraction.tools.core_tools import CoreToolContext
    from tableflow.extraction.tools.repair_tools import ast_diagnostics
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--audit', type=Path, required=True)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if not cohort.is_relative_to(ROOT) or not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a new additive workspace replay.')
    audit = read(args.audit)
    candidates = [row for row in audit['rows'] if row['task_id'] == args.task_id
        and 'tool_static_rejection' in row['observed_as'] and not row['new']['blocking_issues']
        and not row['new'].get('unexpected_output_names')]
    if not candidates:
        raise SystemExit('No recorded static rejection is eligible.')
    task_root = cohort / 'cohort' / (args.task_id + '__enhanced')
    summary, config = read(task_root / 'trial/summary.json'), read(task_root / 'preflight/trial_config.json')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    public = benchmark / 'examples' / args.task_id
    for name, digest in config['public_input_hashes'].items():
        path = (public / name).resolve()
        if not path.is_relative_to(public.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Public starting data/code changed; no replay permitted.')
    task = next(task for task in load_tasks(benchmark / 'examples/spider2-dbt.jsonl')
                if task.instance_id == args.task_id)
    output.mkdir(parents=True)
    reports, seen = [], set()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids network')):
        with tempfile.TemporaryDirectory(prefix='owned-replay-', dir=output) as folder:
            directory = Path(folder).resolve()
            assert directory.is_relative_to(output)
            workspace = materialize_public_workspace(task, spider2_dbt_root=benchmark, workspace=directory / 'project')
            specs, _, evidence = export_sources(workspace, directory / 'sources')
            for candidate in candidates:
                request_file = ROOT / candidate['recorded_request']
                if hashlib.sha256(request_file.read_bytes()).hexdigest() != candidate['recorded_request_sha256']:
                    raise ValueError('Saved request changed.')
                packet, question = None, None
                for message in read(request_file).get('messages') or []:
                    for text in text_parts(message.get('content')):
                        marker = 'RepairPacket JSON:\n'
                        if marker in text:
                            packet, _ = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])
                            question = text.split(marker, 1)[0].removeprefix('Question:\n').strip()
                if packet is None:
                    raise ValueError('Original repair context unavailable.')
                context = CoreToolContext(question=question, datasource_specs=specs,
                    required_columns=packet['required_columns'], semantic_context=packet.get('semantic_context', ''))
                actual = fingerprint(context.schema_context['tables'])
                expected = fingerprint(packet['candidate_schema'])
                if actual != expected:
                    raise ValueError('Starting data schema/row counts differ from recorded runtime; refusing approximate replay.')
                matching_calls = [call for call in summary['record']['metadata']['extraction_module_calls']
                    if call.get('input_scope', {}).get('effective_mode') == 'all' and call['source_bridge'] == evidence]
                if not matching_calls:
                    raise ValueError('Fresh full export does not match a saved all-source bridge.')
                sql = candidate['old']['canonical_sql']
                if sql in seen:
                    continue
                seen.add(sql)
                diagnostic = ast_diagnostics(sql, context.schema_context['tables'], packet['required_columns'])
                if diagnostic['blocking_issues'] or diagnostic['unexpected_output_names']:
                    raise ValueError('The same captured query no longer clears the static gate.')
                context.resolved_tool_policy = 'repair_specialist'
                started = time.perf_counter()
                response = json.loads(context.execute_sql(sql)['content'][0]['text'])
                result = context.last_success or {}
                reports.append({'task_id': args.task_id, 'sql_sha256': candidate['sql_sha256'],
                    'old_blocking_issues': candidate['old']['blocking_issues'],
                    'new_static_gate_clear': True, 'original_source_hashes_verified': True,
                    'schema_and_row_counts_match': True, 'full_export_bridge_matches_record': True,
                    'execution_success': bool(result), 'row_count': result.get('row_count'),
                    'elapsed_seconds': time.perf_counter() - started,
                    'execution_error': response.get('error') or response.get('error_message'),
                    'result_sha256': hashlib.sha256(json.dumps(result.get('data'), default=str,
                        sort_keys=True).encode()).hexdigest() if result else None})
    report = {'model_calls': 0, 'model_api_cost_usd': 0, 'task_id': args.task_id,
        'official_scores_modified': False, 'official_correctness_verified': False,
        'scope': 'Same saved repair SQL on hash-verified full public starting data; no hidden answer or new model output.',
        'queries_replayed': len(reports), 'execution_successes': sum(row['execution_success'] for row in reports),
        'rows': reports}
    with (output / 'report.json').open('x', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps(report))


if __name__ == '__main__':
    main()
