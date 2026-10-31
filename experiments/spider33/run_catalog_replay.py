"""Replay one actual Entry boundary, optional inputs only; at most four requests."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import urlparse
import zipfile

import diagnose_four_calls as helpers

ROOT = helpers.ROOT
PARENT = ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1'


def journal_rows(output, name):
    return [json.loads(line) for file in (output / name).glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines()]


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, default=str)
    key = os.environ.get('BIRD_API_KEY')
    if key:
        text = text.replace(key, '[REDACTED]')
    path.write_text(text, encoding='utf-8')


def prepare(output, cache):
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
    from extraction.spider2_dbt.module_adapter import export_sources, candidate_input_plans
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    from tableflow.extraction import prepare_logical_inputs, prepare_input_catalog, rank_input_definitions
    parent_manifest = json.loads((PARENT / 'experiment_manifest.json').read_text(encoding='utf-8'))
    allowed_changes = {'tableflow/extraction/__init__.py', 'tableflow/extraction/core/input_catalog.py'}
    current_files = {path.relative_to(ROOT / 'src').as_posix()
                     for path in (ROOT / 'src/tableflow/extraction').rglob('*.py')}
    if current_files - set(parent_manifest['source_hashes']) - allowed_changes:
        raise ValueError('Unexpected additional product files; review before any paid replay.')
    for relative, expected in parent_manifest['source_hashes'].items():
        if relative not in allowed_changes and hashlib.sha256((ROOT / 'src' / relative).read_bytes()).hexdigest() != expected:
            raise ValueError('Unexpected product drift from actual parent call: ' + relative)
    trial = PARENT / 'pilot/tickit002__enhanced/trial'
    config = json.loads((trial / 'trial_config.json').read_text(encoding='utf-8'))
    workspace = ROOT / 'external/spider2-upstream/spider2-dbt/examples/tickit002'
    for relative, expected in config['public_input_hashes'].items():
        path = (workspace / relative).resolve()
        if not path.is_relative_to(workspace.resolve()) or not path.is_file():
            raise ValueError('Original public input is unavailable: ' + relative)
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                raise ValueError('Original public input changed: ' + relative)
    summary = json.loads((trial / 'summary.json').read_text(encoding='utf-8'))
    call = summary['record']['metadata']['extraction_module_calls'][0]
    packet_path = (trial / 'module-artifacts' / call['module_request']['snapshot_path']).resolve()
    if not packet_path.is_relative_to((trial / 'module-artifacts').resolve()):
        raise ValueError('Actual request snapshot escapes its artifact directory.')
    raw = packet_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != call['module_request']['sha256']:
        raise ValueError('Actual parent request snapshot changed.')
    packet = json.loads(raw)
    docs = json.loads(packet['semantic_context'])
    if packet['required_columns'] != call['module_request']['required_columns'] or not docs.get('untrusted_sql_proposal'):
        raise ValueError('Missing actual contract/proposal; no paid replay allowed.')
    if (docs.get('public_logical_model_context') or {}).get('variable_resolution', {}).get('cli_vars') != {}:
        raise ValueError('Actual caller variable overrides are unknown; do not guess a candidate graph.')
    specs, bindings, _ = export_sources(workspace, cache / 'physical')
    dependencies = logical_dependency_context(workspace, docs['untrusted_sql_proposal'], bindings, cli_vars={})
    plan = build_public_input_plan(docs['untrusted_sql_proposal'], bindings, dependencies)
    if plan['status'] != 'ready' or plan['requested_inputs'] != packet['input_aliases']:
        raise ValueError('Reconstructed primary input set differs from the actual call.')
    task_file = workspace.parent / 'spider2-dbt.jsonl'
    instruction = next(row['instruction'] for row in map(json.loads, task_file.read_text(encoding='utf-8').splitlines())
                       if row['instance_id'] == 'tickit002')
    definitions, names, skipped = candidate_input_plans(workspace,
        instruction + ' ' + Path(packet['model_path']).stem + ' ' + ' '.join(packet['required_columns']), bindings, plan,
        model_name=Path(packet['model_path']).stem, cli_vars={})
    baseline = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
        cache_directory=cache / 'baseline')
    candidate = prepare_input_catalog(specs, definitions, plan['requested_inputs'], candidate_inputs=names,
        cache_directory=cache / 'candidate')
    if baseline['status'] != 'prepared' or candidate['status'] != 'prepared':
        raise ValueError('Input preparation failed; no partial or silently broadened replay.')
    accepted = candidate['input_catalog']['selected_candidates']
    if not accepted:
        raise ValueError('No additional valid public input; decline an uninformative paid pair.')
    for item in (baseline, candidate):
        primary_evidence = {row['name']: row for row in item['evidence']}
        for old in call['input_scope']['evidence']:
            new = primary_evidence.get(old['name'])
            if not new or new['rows'] != old['rows'] or new['definition_sha256'] != old['definition_sha256']:
                raise ValueError('Original primary input definition/population differs: ' + old['name'])
    candidate_packet = json.loads(raw)
    candidate_docs = json.loads(candidate_packet['semantic_context'])
    candidate_packet['input_aliases'] = [row['name'] for row in candidate['preferred_datasources']]
    candidate_docs['provided_upstream_inputs'] = candidate_packet['input_aliases']
    for name in accepted:
        candidate_docs['source_bindings'][name] = ['main', name]
    candidate_docs['optional_input_candidates'] = rank_input_definitions(packet['question'],
        [item for item in definitions if item['name'] in accepted], seed_names=accepted,
        maximum_characters=2000, maximum_documents=2, maximum_definition_characters=1000)
    candidate_docs['candidate_scope'] = ('Extra inputs are optional public alternatives, not authoritative choices. '
        'The caller proposal may choose the wrong business entity. Verify meaning, do not force an alternative '
        'or silently drop unmatched rows.')
    candidate_packet['semantic_context'] = json.dumps(candidate_docs, ensure_ascii=False)
    assert candidate_packet['question'] == packet['question']
    assert candidate_packet['required_columns'] == packet['required_columns']
    assert candidate_packet['output_contract_options'] == packet['output_contract_options']
    write(output / 'baseline_request.json', packet)
    write(output / 'candidate_request.json', candidate_packet)
    proof = {'actual_parent_request_sha256': hashlib.sha256(raw).hexdigest(),
        'parent_public_files_hash_verified': len(config['public_input_hashes']),
        'baseline_question_contract_and_context_exact': True,
        'candidate_question_and_contract_exact': True,
        'primary_aliases': packet['input_aliases'], 'candidate_aliases': candidate_packet['input_aliases'],
        'candidate_translation_skips': skipped, 'candidate_catalog': candidate['input_catalog'],
        'model_calls': 0, 'is_full_project_replay': False, 'official_score': None,
        'scope': 'Actual captured Entry call only; no outer planning and no full-task accuracy claim.'}
    write(output / 'replay_preflight.json', proof)
    return specs, [('baseline', packet, baseline), ('candidate', candidate_packet, candidate)], config, proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true', help='Requires a new explicit four-request user approval.')
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Fresh output required; never resume or automatically retry a paid replay.')
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    sys.path.insert(0, str(ROOT / 'src'))
    journal = helpers.load('catalog_replay_journal', helpers.SCRIPTS / 'run_extraction_baseline.py')
    journal.activate_source_root(str(source))
    with tempfile.TemporaryDirectory(prefix='owned-request-inputs-', dir=output) as folder:
        cache = Path(folder).resolve()
        assert cache.is_relative_to(output)
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Replay preparation forbids network')):
            specs, jobs, config, proof = prepare(output, cache)
        runtime = set(source.rglob('*.py'))
        runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
        runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
        runtime.update([Path(__file__), Path(helpers.__file__), helpers.SCRIPTS / 'run_extraction_baseline.py',
                        helpers.SCRIPTS / 'run_spider2_module_trial.py'])
        hashes = {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(runtime)}
        manifest = {'diagnostic_only': True, 'official_score': None, 'maximum_model_requests': 4,
            'maximum_requests_per_profile': 2, 'profiles': ['baseline', 'candidate'], 'run_models': args.run_models,
            'automatic_expansion': False, 'paid_retries': False, 'runtime_hashes': hashes,
            'generation': 'Same current public Entry/enhanced flags; two-request diagnostic cap, not full project20.',
            'replay_proof': proof}
        write(output / 'experiment_manifest.json', manifest)
        with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
            for name in hashes:
                archive.write(ROOT / name, name)
        if not args.run_models:
            print(json.dumps({'offline_replay_ready': True, 'model_calls': 0,
                'primary_aliases': proof['primary_aliases'], 'candidate_aliases': proof['candidate_aliases']}))
            return
        runpy.run_path(str(ROOT / 'config.local.py'))
        queue = helpers.load('catalog_replay_quota', helpers.SCRIPTS / 'run_spider2_module_paired.py')

        def snapshot():
            quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
            journal.append_json(output / 'quota_checks.jsonl', {
                'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': quota})
            return quota

        initial = snapshot()
        if initial['total_available'] < 25000000:
            raise SystemExit('Account reserve reached; no model request made.')
        os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
        journal.initialize(config['model'], str(output), 'format_adaptive')
        trial_budget = helpers.load('catalog_replay_common_transport', helpers.SCRIPTS / 'run_spider2_module_trial.py')
        from types import SimpleNamespace
        common_budget = trial_budget.install_budget(4, SimpleNamespace(runtime_metadata={}), output,
            native_output_limit=config['module_generation_policy']['effective_max_output_tokens'])
        budget = helpers.install_guard(urlparse(os.environ['BIRD_API_BASE']).hostname, output, per_cell_limit=2)
        from tableflow.extraction import ExtractionEntry, inline_logical_inputs
        from tableflow.extraction.core.logical_inputs import _query
        from tableflow.extraction.core.native_engine import execute_native_sql
        rows = []
        try:
            for name, packet, prepared in jobs:
                if not all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest for path, digest in hashes.items()):
                    raise RuntimeError('Runtime drift before dispatch.')
                budget['cell'] = name
                journal._task_key = name
                (output / name).mkdir()
                entry = ExtractionEntry(model_name=config['model'], fast_model_name=config['model'],
                    base_savedir=str(output / name / 'sdk'), pipeline_mode='hybrid', max_turns=2,
                    fast_api_base=os.environ['BIRD_API_BASE'], fast_api_key=os.environ['BIRD_API_KEY'],
                    fast_context_mode='format_adaptive', fast_request_timeout_seconds=180,
                    repair_mode='evidence_v2', fast_column_alignment=True,
                    fast_role_bridge=True, fast_singular_grain=True, fast_descriptive_binding=True,
                    fast_candidate_mode='off')
                row = {'profile': name, 'official_score': None, 'generation_success': False, 'artifact_success': False}
                started = time.monotonic()
                try:
                    result = entry.extract(question=packet['question'], required_columns=packet['required_columns'],
                        semantic_context=packet['semantic_context'], datasource_specs=prepared['preferred_datasources'],
                        **packet['output_contract_options'])
                    row.update(generation_success=bool(result.get('success')), error=result.get('error'), sql=result.get('last_sql'))
                    if result.get('success'):
                        frame = execute_native_sql(prepared['preferred_datasources'], result['last_sql'])
                        row.update(rows=len(frame), columns=list(frame.columns),
                            used_inputs=sorted(_query(result['last_sql'])[1]),
                            expanded_sql=inline_logical_inputs(result['last_sql'], prepared.get('prepared_definitions') or []))
                        frame.to_parquet(output / name / 'candidate.parquet', index=False)
                        row['artifact_success'] = True
                except Exception as exc:
                    row.update(error_type=type(exc).__name__, error=str(exc)[:1200])
                row.update(seconds=time.monotonic() - started, requests=budget['per_cell'].get(name, 0))
                rows.append(row)
                write(output / name / 'report.json', row)
                print(json.dumps({key: row.get(key) for key in ('profile', 'generation_success', 'rows', 'requests', 'seconds')}), flush=True)
                starts, ends = journal_rows(output, 'attempt-starts'), journal_rows(output, 'usage-ledger')
                if ({row['attempt_id'] for row in starts} != {row['attempt_id'] for row in ends}
                        or any(row.get('http_status') != 200 for row in ends)):
                    break
        finally:
            budget['cell'] = None
            starts, ends = journal_rows(output, 'attempt-starts'), journal_rows(output, 'usage-ledger')
            start_ids, end_ids = {row['attempt_id'] for row in starts}, {row['attempt_id'] for row in ends}
            report = {'diagnostic_only': True, 'official_score': None, 'request_budget': budget, 'rows': rows,
                'common_transport_budget': common_budget,
                'requests_started': len(starts), 'requests_completed': len(ends),
                'unfinished_attempt_ids': sorted(start_ids - end_ids),
                'request_journal_matches_guard': len(starts) == len(start_ids) == budget['used'],
                'http_errors': sum(row.get('http_status') != 200 for row in ends),
                'unknown_usage_responses': sum(not row.get('usage_known') for row in ends),
                'runtime_unchanged': all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest
                                         for path, digest in hashes.items()), 'no_automatic_expansion': True}
            write(output / 'report.json', report)
            try:
                final = snapshot()
                report.update(observed_account_delta_usd=(initial['total_available'] - final['total_available']) / 500000,
                              last_observed_balance_usd=final['total_available'] / 500000)
            except Exception as exc:
                report['final_quota_error'] = type(exc).__name__
            write(output / 'request_guard.json', budget)
            write(output / 'report.json', report)
            print(json.dumps({key: report.get(key) for key in ('request_budget', 'observed_account_delta_usd',
                                                              'last_observed_balance_usd')}), flush=True)


if __name__ == '__main__':
    main()
