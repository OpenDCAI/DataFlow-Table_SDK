"""One isolated module/DBT trial with shared request budget and durable accounting.

Use --preflight first. A parent may schedule these workers independently; no
automatic task retry or silent switch to the historical project-only adapter.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
import threading
import subprocess
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parents[4]
for directory in (ROOT / 'src', ROOT / 'packages/tableflow-bench/extraction/src'):
    sys.path.insert(0, str(directory))


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding='utf-8')


def project_generator_type(strategy):
    from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
    if strategy == 'agent':
        return ModuleDbtGenerator
    if strategy != 'public_worklist_first':
        raise ValueError('Unknown isolated project strategy.')
    # Opt-in research code is frozen alongside the harness; it is not a
    # different SQL engine or a silently installed product default.
    sys.path.insert(0, str(ROOT / 'experiments/spider33'))
    from worklist_first_generator import WorklistFirstGenerator
    return WorklistFirstGenerator


def transport_failure_policy():
    return {'stop_before_next_model_dispatch': True,
            'automatic_retry': False, 'unknown_usage_stops_trial': True}


def native_execution_policy():
    return {'mode': 'unrestricted'}


def initialize_journal(journal, args, source):
    journal.initialize(args.model, str(args.output), 'format_adaptive', str(source), stop_on_transport_error=True)


def configured_generator(args, source, *, api_base, api_key):
    generator_class = project_generator_type(args.module_project_strategy)
    return generator_class(model=args.model, api_base=api_base, api_key=api_key,
        dbt_executable=str(args.dbt_executable.resolve()),
        max_turns=args.max_model_steps, completion_grace_turns=0, transport_retries=0,
        request_timeout_seconds=args.project_request_timeout_seconds, max_action_tokens=None, agent_mode='project_actions',
        profile=args.profile, source_root=source, artifact_dir=args.output / 'module-artifacts',
        module_request_timeout_seconds=args.module_request_timeout_seconds,
        module_candidate_mode=args.module_candidate_mode, module_quality_preset=args.module_quality_preset,
        module_plan_mode=args.module_plan_mode,
        module_provided_relation_mode=args.module_provided_relation_mode,
        provided_completion_mode=args.provided_completion_mode,
        module_context_mode=args.module_context_mode, module_input_mode=args.module_input_mode,
        module_generation_mode=args.module_generation_mode,
        module_repair_policy_mode=getattr(args, 'module_repair_policy_mode', 'legacy'))


def install_budget(limit, generator, output, *, native_output_limit=None):
    original = requests.sessions.Session.request
    lock, state = threading.Lock(), {'used': 0, 'limit': limit}
    host = urlparse(os.environ['BIRD_API_BASE']).hostname

    def request(session, method, url, *args, **kwargs):
        if method.upper() == 'POST' and urlparse(url).hostname == host:
            with lock:
                if (output / 'stop-requested').exists():
                    # The journal records a local cancellation, not another
                    # model step or a provider response with fictitious usage.
                    return original(session, method, url, *args, **kwargs)
                if state['used'] >= limit:
                    generator.runtime_metadata['step_budget_exhausted'] = True
                    response = requests.Response()
                    response.status_code = 400
                    response._content = b'{"error":{"type":"local_model_step_budget_exhausted","message":"Shared model request budget exhausted before dispatch."}}'
                    response.headers['content-type'] = 'application/json'
                    write(output / 'budget_exhausted.json', {**state, 'upstream_dispatched': False})
                    return response
                state['used'] += 1
            session.get_adapter(url).max_retries = requests.adapters.Retry(total=0)
            kwargs['allow_redirects'] = False
            payload = kwargs.get('json') or {}
            if native_output_limit is not None and payload.get('max_tokens') == 1200 and not payload.get('tools'):
                # The older frozen public API cannot configure its hardcoded
                # native SQL cap. Apply one declared transport policy to both
                # versions, without changing either product implementation.
                kwargs['json'] = {**payload, 'max_tokens': native_output_limit}
                with (output / 'transport-overrides.jsonl').open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'request_number': state['used'], 'product_max_tokens': 1200,
                        'effective_max_tokens': native_output_limit, 'policy': 'common_native_sql_generation_limit'}) + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
        return original(session, method, url, *args, **kwargs)

    requests.sessions.Session.request = request
    return state


def classify_parse(returncode, output, *, workspace=None):
    if returncode == 0:
        return 'parsed'
    text = output.lower()
    if 'no dbt_project.yml found' in text or 'failed to read package' in text or 'could not find adapter' in text:
        return 'environment_failure'
    if 'compilation error' in text and ('depends on a node named' in text or 'depends on a source named' in text) and 'was not found' in text:
        return 'task_missing_models'
    if (workspace is not None and 'registered adapter: duckdb' in text
            and 'compilation error' in text and 'dbt found two sources with the name' in text):
        paths = re.findall(r'^\s*-\s+source\.[^\r\n()]+\(([^\r\n()]+\.ya?ml)\)\s*$', output, re.M | re.I)
        files = [workspace / value.replace('\\', '/').strip() for value in paths]
        ignored = {'target', 'logs', '.git', '_tableflow_source_bindings'}
        if len(files) >= 2 and all(file.is_file() and file.resolve().is_relative_to(workspace.resolve())
                                  and not ignored.intersection(file.relative_to(workspace).parts) for file in files):
            return 'task_public_metadata_error'
    if workspace is not None and all(marker in text for marker in (
            'registered adapter: duckdb', 'parsing error', 'syntax error near line')):
        match = re.search(r'error reading [^\r\n:]+:\s*(.+?\.ya?ml)\s*-\s*runtime error', text)
        if match:
            reported = match[1].replace('\\', '/').strip()
            ignored = {'target', 'logs', '.git'}
            candidates = [file for file in workspace.rglob('*')
                          if file.is_file() and file.suffix.lower() in {'.yml', '.yaml'}
                          and not ignored.intersection(file.relative_to(workspace).parts)
                          and file.resolve().is_relative_to(workspace.resolve())
                          and ('/' + file.relative_to(workspace).as_posix().lower()).endswith('/' + reported)]
            if len(candidates) == 1:
                return 'task_public_metadata_error'
    return 'unclassified_failure'


def _gold_self_match_worker(root, evaluations, sender):
    try:
        from extraction.spider2_dbt.score import _load_matcher
        matcher = _load_matcher(Path(root))
        sender.send({'success': any(bool(matcher(item['gold'], **item)) for item in evaluations)})
    except Exception as exc:
        sender.send({'success': False, 'error': str(exc)})
    finally:
        sender.close()


def gold_self_match(root, evaluations, task_id, timeout_seconds=45):
    params = []
    for evaluation in evaluations:
        item = dict(evaluation['parameters'])
        item['gold'] = str(root / 'evaluation_suite/gold' / task_id / item['gold'])
        params.append(item)
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_gold_self_match_worker, args=(str(root), params, sender))
    process.start()
    sender.close()
    process.join(timeout_seconds)
    if process.is_alive():
        process.terminate()
        process.join(5)
        result = {'success': False, 'error': 'official_gold_self_match_timeout'}
    elif receiver.poll():
        result = receiver.recv()
    else:
        result = {'success': False, 'error': 'official_gold_self_match_process_failed'}
    receiver.close()
    return result


def offline_constructor_preflight(args, source):
    """Select the frozen package before any experimental factory imports it."""
    from unittest.mock import patch
    spec = importlib.util.spec_from_file_location('preflight_source_isolation', Path(__file__).with_name('run_extraction_baseline.py'))
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    journal.activate_source_root(str(source))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Constructor preflight forbids HTTP')):
        configured_generator(args, source, api_base='http://offline.invalid/v1', api_key='offline')
    return journal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--profile', choices=['control', 'enhanced'], required=True)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--model', default='claude-sonnet-5')
    parser.add_argument('--dbt-executable', type=Path, required=True)
    parser.add_argument('--max-model-steps', type=int, default=20)
    parser.add_argument('--module-max-output-tokens', type=int, default=8192)
    parser.add_argument('--module-request-timeout-seconds', type=float, default=180)
    parser.add_argument('--module-candidate-mode', choices=['off', 'adaptive'], default='off',
                        help='Opt-in candidate strategy for the enhanced product only; shared step limit is unchanged.')
    parser.add_argument('--module-quality-preset', choices=['profile', 'enhanced'], default='profile',
                        help='Use enhanced quality flags in both arms for a candidate-only ablation.')
    parser.add_argument('--module-plan-mode', choices=['model', 'compiled_first'], default='model',
                        help='Opt-in execution of a complete caller plan before model fallback; enhanced arm only.')
    parser.add_argument('--module-provided-relation-mode', choices=['off', 'initial_snapshot'], default='off',
                        help='Reuse frozen provided tables; report separately from SQL reasoning.')
    parser.add_argument('--provided-completion-mode', choices=['off', 'all_missing'], default='off',
                        help='Opt-in original-database reuse baseline when all missing public contracts are covered.')
    parser.add_argument('--module-context-mode', choices=['prefix', 'task_relevant', 'input_aware'], default='prefix')
    parser.add_argument('--module-input-mode', choices=['all', 'logical', 'logical_catalog'], default='all')
    parser.add_argument('--module-generation-mode', choices=['proposal', 'contract_first'], default='proposal',
                        help='Experimental per-model contract delegation; no new request allowance.')
    parser.add_argument('--module-project-strategy', choices=['agent', 'public_worklist_first'], default='agent',
                        help='Opt-in public missing-model bootstrap, then normal verification under the same shared20 budget.')
    parser.add_argument('--project-request-timeout-seconds', type=float, default=90)
    parser.add_argument('--module-repair-policy-mode', choices=['legacy', 'adaptive_evidence'], default='legacy')
    parser.add_argument('--scorer-timeout-seconds', type=float, default=180)
    parser.add_argument('--gold-self-match-timeout-seconds', type=float,
                        help='Offline reference self-test only; defaults to the candidate scorer guard.')
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--preflight-proof', type=Path)
    args = parser.parse_args()
    if args.max_model_steps < 1:
        parser.error('A positive request budget is required.')
    if args.module_max_output_tokens < 1200 or args.module_request_timeout_seconds <= 0:
        parser.error('The common module output cap must be at least 1200 and its request timeout positive.')
    if args.project_request_timeout_seconds <= 0:
        parser.error('The project transport timeout must be positive.')
    if args.gold_self_match_timeout_seconds is None:
        args.gold_self_match_timeout_seconds = args.scorer_timeout_seconds
    if args.gold_self_match_timeout_seconds <= 0:
        parser.error('The offline reference self-test timeout must be positive.')
    if args.module_generation_mode == 'contract_first' and (
            args.profile != 'enhanced' or args.module_input_mode not in {'all', 'logical'}
            or args.module_plan_mode != 'model' or args.max_model_steps != 20):
        parser.error('Contract-first requires enhanced/model, all or explicit logical inputs, and the shared20 request limit.')
    if args.module_project_strategy != 'agent' and (
            args.module_generation_mode != 'contract_first' or args.profile != 'enhanced'
            or args.module_input_mode not in {'all', 'logical'} or args.module_plan_mode != 'model' or args.max_model_steps != 20):
        parser.error('Public-worklist strategy requires enhanced contract-first/model, all or explicit logical inputs, and the shared20 limit.')
    args.output = args.output.resolve()
    if (args.output / 'trial_config.json').exists():
        raise SystemExit('Use a new trial directory; this command never silently retries a previous task.')
    if not args.preflight:
        if args.preflight_proof is None:
            raise SystemExit('A successful task/profile-specific offline preflight proof is required before any API work.')
        proof = json.loads(args.preflight_proof.read_text(encoding='utf-8'))
        from extraction.spider2_dbt.provided_completion import trial_proof_ready
        if (not trial_proof_ready(proof, args.provided_completion_mode) or proof.get('task_id') != args.task_id
                or proof.get('profile') != args.profile):
            raise SystemExit('Preflight proof is not ready or belongs to a different task/profile.')
    source = args.source_root.resolve()
    if not (source / 'tableflow/extraction/extraction_entry.py').is_file():
        raise SystemExit('Frozen product source is missing.')
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    tasks = {task.instance_id: task for task in load_tasks(args.root / 'examples/spider2-dbt.jsonl')}
    if args.task_id not in tasks:
        raise SystemExit('Unknown public task')
    root = args.root.resolve()
    if not args.dbt_executable.is_file():
        raise SystemExit('dbt executable is missing; no API request made.')
    gold_meta = root / 'evaluation_suite/gold/spider2_eval.jsonl'
    gold = {row['instance_id']: row for line in gold_meta.read_text().splitlines()
            if line.strip() for row in [json.loads(line)]}
    gold_rows = gold[args.task_id]['evaluation']
    gold_rows = gold_rows if isinstance(gold_rows, list) else [gold_rows]
    missing_gold = [row['parameters']['gold'] for row in gold_rows
                    if not (root / 'evaluation_suite/gold' / args.task_id / row['parameters']['gold']).is_file()]
    if missing_gold:
        if args.preflight:
            write(args.output / 'preflight.json', {'ready_for_model': False, 'task_id': args.task_id,
                  'profile': args.profile, 'model_calls': 0, 'gold_self_match': {
                      'success': False, 'error': 'official_reference_input_missing', 'missing_files': missing_gold}})
            return
        raise SystemExit('Task gold file missing; refusing billable work that cannot be scored.')
    project = root / 'examples' / args.task_id
    public_hashes = {}
    for file in sorted(project.rglob('*')):
        if not file.is_file() or {'target', 'logs', '.git', '__pycache__'}.intersection(file.relative_to(project).parts):
            continue
        with file.open('rb') as handle:
            public_hashes[file.relative_to(project).as_posix()] = hashlib.file_digest(handle, 'sha256').hexdigest()
    from extraction.spider2_dbt.engine_budget import bridge_execution_policy
    config = {'profile': args.profile, 'task_id': args.task_id, 'model': args.model,
        'source_root': str(source), 'shared_model_request_limit': args.max_model_steps,
        'time_utc': datetime.now(timezone.utc).isoformat(), 'preflight_only': args.preflight,
        'historical_scores_comparable': False,
        'module_generation_policy': {'product_native_default': 1200, 'effective_max_output_tokens': args.module_max_output_tokens,
                                     'repair_policy_mode': args.module_repair_policy_mode,
                                     'module_request_timeout_seconds': args.module_request_timeout_seconds,
                                     'enhanced_candidate_mode': args.module_candidate_mode,
                                     'quality_preset': args.module_quality_preset,
                                     'enhanced_plan_mode': args.module_plan_mode,
                                     'enhanced_provided_relation_mode': args.module_provided_relation_mode,
                                     'enhanced_provided_completion_mode': args.provided_completion_mode,
                                     'enhanced_context_mode': args.module_context_mode,
                                     'enhanced_input_mode': args.module_input_mode,
                                     'module_generation_mode': args.module_generation_mode,
                                     'native_execution_budget': native_execution_policy(),
                                     'bridge_execution_policy': bridge_execution_policy(),
                                     'project_strategy': args.module_project_strategy,
                                     'applied_at': 'common_transport_boundary_for_both_frozen_versions'},
        'scorer_timeout_seconds': args.scorer_timeout_seconds,
        'gold_self_match_timeout_seconds': args.gold_self_match_timeout_seconds,
        'project_request_timeout_seconds': args.project_request_timeout_seconds,
        'scorer_policy': {'duckdb_connection_threads': 1, 'official_comparison': 'unmodified'},
        'transport_failure_policy': transport_failure_policy(),
        'public_input_hashes': public_hashes,
        'harness_sources': {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in
            [Path(__file__), ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/provided_results.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/provided_completion.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_context.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/public_docs.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/writeback.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/public_inputs.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/engine_budget.py',
             ROOT / 'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py',
             ROOT / 'src/tableflow/core/openai_anthropic_proxy.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/runner.py'] + (
                 [ROOT / 'experiments/spider33/public_model_worklist.py',
                  ROOT / 'experiments/spider33/worklist_first_generator.py']
                 if args.module_project_strategy == 'public_worklist_first' else [])},
        'sources': {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((source / 'tableflow/extraction').rglob('*.py'))}}
    write(args.output / 'trial_config.json', config)
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    if args.preflight:
        import tempfile
        from unittest.mock import patch
        def phase(name):
            write(args.output / 'preflight_phase.json', {'phase': name, 'model_calls': 0,
                'time_utc': datetime.now(timezone.utc).isoformat()})
        phase('offline_constructor')
        journal = offline_constructor_preflight(args, source)
        from extraction.spider2_dbt.module_adapter import (export_sources, prepare_module_workspace, model_contract,
                                                          semantic_documentation, public_project_context)
        from extraction.spider2_dbt.public_docs import public_documentation_blocks
        from extraction.spider2_dbt.module_context import logical_dependency_context, module_question, module_documentation
        from tableflow.extraction import ExtractionEntry
        from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
        from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
        from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
        import inspect
        entry_file = str(Path(inspect.getfile(ExtractionEntry)).resolve())
        if Path(entry_file) != source / 'tableflow/extraction/extraction_entry.py':
            raise SystemExit('Wrong runtime imported in offline preflight.')
        phase('official_gold_self_match')
        self_match = gold_self_match(root, gold_rows, args.task_id, timeout_seconds=args.gold_self_match_timeout_seconds)
        if not self_match['success']:
            write(args.output / 'preflight.json', {'ready_for_model': False, 'task_id': args.task_id,
                  'profile': args.profile, 'model_calls': 0, 'gold_self_match': self_match})
            print(json.dumps({'task_id': args.task_id, 'gold_self_match': self_match, 'model_calls': 0}))
            return
        with tempfile.TemporaryDirectory(prefix='spider-module-preflight-') as directory:
            phase('copy_public_workspace')
            workspace = materialize_public_workspace(tasks[args.task_id], spider2_dbt_root=root,
                                                     workspace=Path(directory) / 'project')
            completion_probe = {'status': 'disabled'}
            if args.profile == 'enhanced' and args.provided_completion_mode == 'all_missing':
                from extraction.spider2_dbt.provided_completion import plan_provided_database
                completion_probe = plan_provided_database(workspace, allow_reuse=True)
                if completion_probe['status'] == 'ready':
                    from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
                    from extraction.spider2_dbt.runner import _snapshot, _provided_deliverable
                    before = _snapshot(workspace)
                    baseline = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                        dbt_executable=str(args.dbt_executable), source_root=source, provided_completion_mode='all_missing')
                    with patch('requests.sessions.Session.request', side_effect=AssertionError('No model call')):
                        requested, usage, actions = baseline.run(tasks[args.task_id], workspace=workspace)
                    if (_provided_deliverable(workspace, requested, before, baseline) != completion_probe['path']
                            or any(usage.values()) or _snapshot(workspace) != before):
                        raise SystemExit('Provided-input delivery failed its no-model offline gate.')
                    report = {'task_id': args.task_id, 'profile': args.profile, 'model_calls': 0,
                        'pipeline': 'provided_input_database_reuse_baseline',
                        'ready_for_trial': True, 'ready_for_model': False,
                        'provided_completion_probe': completion_probe, 'official_gold_self_match': True,
                        'project_state': 'provided_database_reuse', 'scorer_policy': config['scorer_policy'],
                        'transport_failure_policy': config['transport_failure_policy'],
                        'gold_self_match_timeout_seconds': args.gold_self_match_timeout_seconds,
                        'sources': config['sources'], 'harness_sources': config['harness_sources'],
                        'module_generation_policy': config['module_generation_policy'],
                        'scorer_timeout_seconds': args.scorer_timeout_seconds,
                        'project_request_timeout_seconds': args.project_request_timeout_seconds,
                        'public_input_hashes': public_hashes}
                    write(args.output / 'preflight.json', report)
                    print(json.dumps({'task_id': args.task_id, 'pipeline': report['pipeline'],
                                      'ready_for_trial': True, 'ready_for_model': False, 'model_calls': 0}))
                    return
            phase('prepare_public_workspace')
            preparation = prepare_module_workspace(workspace)
            provided_probe = {'enabled': False}
            if args.profile == 'enhanced' and args.module_provided_relation_mode == 'initial_snapshot':
                from extraction.spider2_dbt.provided_results import snapshot_provided_relations, prepare_snapshot_reuse
                phase('provided_relation_snapshots')
                provided = snapshot_provided_relations(workspace)
                provided_probe = {'enabled': True, 'eligible_relations': len(provided['relations']),
                    'model_calls': 0, 'snapshot_bytes': provided['snapshot_bytes'], 'skips': provided['skips']}
                if provided['relations']:
                    row = provided['relations'][0]
                    reuse = prepare_snapshot_reuse(workspace, provided, name=row['name'],
                        contract=model_contract(workspace, workspace / 'models' / (row['name'] + '.sql')))
                    with patch.object(ExtractionEntry, '_build_agent', side_effect=AssertionError('Reuse cannot call a model')):
                        observed = ExtractionEntry(model_name='offline').extract(question='Retrieve the provided relation.',
                            datasource_specs=[reuse['datasource']], required_columns=reuse['required_columns'],
                            semantic_context=semantic_documentation(model_contract(workspace,
                                workspace / 'models' / (row['name'] + '.sql'))),
                            declared_sql=reuse['execution_sql'], declared_fallback=False)
                    if not observed.get('success'):
                        raise SystemExit('Provided relation offline execution failed; no API request made.')
                    provided_probe['real_entry_execution_verified'] = True
            context_mode = args.module_context_mode if args.profile == 'enhanced' else 'prefix'
            project_context = public_project_context(workspace, preparation,
                objective=tasks[args.task_id].instruction, context_mode=context_mode)
            unavailable = []
            phase('full_source_bridge_export_and_exact_verification')
            specs, bindings, evidence = export_sources(workspace, Path(directory) / 'cache', unavailable_files=unavailable)
            phase('frozen_product_offline_entry')
            options = dict(model_name='offline', fast_model_name='offline', fast_api_base='http://offline.invalid/v1',
                           fast_api_key='offline', fast_context_mode='format_adaptive', pipeline_mode='hybrid',
                           repair_mode='evidence_v2')
            if args.profile == 'enhanced' or args.module_quality_preset == 'enhanced':
                options.update(fast_column_alignment=True, fast_role_bridge=True,
                               fast_singular_grain=True, fast_descriptive_binding=True)
            if args.profile == 'enhanced':
                if args.module_candidate_mode != 'off':
                    options['fast_candidate_mode'] = args.module_candidate_mode
            entry = ExtractionEntry(**options)
            available = [spec for spec, row in zip(specs, evidence) if row['rows'] > 0] or specs
            sql = 'SELECT * FROM "' + available[0]['name'].replace('"', '""') + '" LIMIT 1'
            probe_specs = specs
            input_probe = {'effective_mode': 'all'}
            if args.profile == 'enhanced' and args.module_input_mode in {'logical', 'logical_catalog'}:
                from tableflow.extraction.core.logical_inputs import prepare_logical_inputs
                alias = '__tf_public_input_probe'
                while alias in bindings:
                    alias += '_'
                definition = {'name': alias, 'sql': 'SELECT * FROM "' + available[0]['name'].replace('"', '""') + '"'}
                if args.module_input_mode == 'logical_catalog':
                    from tableflow.extraction import prepare_input_catalog
                    alternative = alias + '_alternative'
                    while alternative in bindings:
                        alternative += '_'
                    prepared_probe = prepare_input_catalog(specs, [definition,
                        {'name': alternative, 'sql': definition['sql']}], [alias],
                        candidate_inputs=[alternative], cache_directory=Path(directory) / 'logical_probe')
                    if alternative not in prepared_probe['input_catalog']['selected_candidates']:
                        raise SystemExit('Offline optional input exposure failed; no model request made.')
                else:
                    prepared_probe = prepare_logical_inputs(specs, [definition], [alias],
                        cache_directory=Path(directory) / 'logical_probe')
                if prepared_probe['status'] != 'prepared':
                    raise SystemExit('Offline logical input preparation failed; no model request made.')
                probe_specs = prepared_probe['preferred_datasources']
                sql = 'SELECT * FROM "' + alias + '" LIMIT 1'
                input_probe = {'effective_mode': 'logical', 'roundtrip': prepared_probe['evidence'], 'model_calls': 0}
                if 'input_catalog' in prepared_probe:
                    input_probe['input_catalog'] = prepared_probe['input_catalog']
            dependencies, proposal, contract, doc_blocks = {}, '', {}, {}
            for file in sorted((workspace / 'models').rglob('*.sql')):
                candidate = file.read_text(encoding='utf-8', errors='replace')
                dependency = logical_dependency_context(workspace, candidate, bindings)
                candidate_contract = model_contract(workspace, file)
                candidate_docs = public_documentation_blocks(workspace, semantic_documentation(candidate_contract))
                if dependency or candidate_docs.get('blocks'):
                    dependencies, proposal, contract, doc_blocks = dependency, candidate, candidate_contract, candidate_docs
                    break
            probe_question = 'Preview one available physical source row.'
            probe_documentation = module_documentation(contract, bindings, proposal, dependencies,
                                                      unavailable_public_sources=unavailable,
                                                      documentation_blocks=doc_blocks)
            fingerprints = [row['sha256'] for row in dependencies.get('definitions', [])
                            + dependencies.get('public_macros', []) + dependencies.get('public_unparsed_metadata', [])
                            + doc_blocks.get('blocks', [])
                            + unavailable]
            captured = {'verified': False}
            def offline_chat(messages, *args, **kwargs):
                text = json.dumps(messages, ensure_ascii=False)
                if not all(digest in text for digest in fingerprints):
                    captured['missing_fingerprints'] = [digest for digest in fingerprints if digest not in text]
                    raise AssertionError('Public dependency context did not reach the real model request.')
                captured['verified'] = True
                captured['calls'] = captured.get('calls', 0) + 1
                return {'content': json.dumps({'sql': sql}), 'usage': {}}
            async def offline_repair(self, *unused, **kwargs):
                fast = kwargs.get('fast_result') or {}
                captured['unexpected_fallback'] = {'error': fast.get('error'), 'sql_history': fast.get('sql_history'),
                                                   'repair_context': kwargs.get('repair_context')}
                return {'success': False, 'error': 'Offline preflight denies all SDK subprocess/network fallback.'}
            with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preflight forbids network')), \
                    patch.object(ClaudeSQLAgent, 'run', new=offline_repair), \
                    patch.object(ClaudeRepairAgent, 'run', new=offline_repair), \
                    patch.object(OpenAISQLAgent, '_chat', side_effect=offline_chat):
                proof = entry.extract(question=probe_question, datasource_specs=probe_specs, semantic_context=probe_documentation)
                declared_probe = {'enabled': False}
                if args.profile == 'enhanced' and args.module_plan_mode == 'compiled_first':
                    calls_before = captured.get('calls', 0)
                    declared = entry.extract(question=probe_question, datasource_specs=probe_specs,
                        semantic_context=probe_documentation, declared_sql=sql)
                    receipt = declared.get('declared_plan_attempt', {})
                    if (not declared.get('success') or receipt.get('status') != 'executed'
                            or captured.get('calls', 0) != calls_before):
                        raise SystemExit('Offline declared-plan execution probe failed or invoked a model.')
                    declared_probe = {'enabled': True, 'verified': True, 'model_calls': 0,
                                      'status': receipt['status']}
            if not proof.get('success'):
                write(args.output / 'offline_probe_failure.json', {'captured': captured,
                    'error': proof.get('error'), 'hybrid_metrics': proof.get('hybrid_metrics')})
                raise SystemExit('Real product entry failed its offline SQL execution probe.')
            env = {**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false', 'PYTHONUTF8': '1'}
            parsed = subprocess.run([str(args.dbt_executable.resolve()), 'parse', '--project-dir', str(workspace),
                '--profiles-dir', str(workspace), '--no-version-check'], cwd=workspace, env=env,
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
            parse_state = classify_parse(parsed.returncode, parsed.stdout + parsed.stderr, workspace=workspace)
        report = {'model_calls': 0, 'data_bridge': evidence, 'official_matcher_loaded': True,
                  'unavailable_public_sources': unavailable, 'scorer_policy': config['scorer_policy'],
                  'transport_failure_policy': config['transport_failure_policy'],
                  'gold_self_match_timeout_seconds': args.gold_self_match_timeout_seconds,
                  'source_root_exists': True, 'task_id': args.task_id, 'actual_entry_file': entry_file,
                  'real_entry_offline_execution_success': True, 'dbt_parse_returncode': parsed.returncode,
                  'workspace_preparation': preparation,
                  'input_scope_probe': input_probe,
                  'public_context_probe': {'effective_mode': context_mode,
                      'character_budget': project_context['preview_character_budget'],
                      'retrieved_descriptions': len((project_context.get('relevant_public_descriptions') or {}).get('documents', [])),
                      'retrieved_input_definitions': len((project_context.get('relevant_input_definitions') or {}).get('documents', [])),
                      'context_budget_used': project_context.get('context_budget_used'),
                      'input_definition_packet_sha256': hashlib.sha256(json.dumps(
                          project_context.get('relevant_input_definitions'), sort_keys=True).encode()).hexdigest(),
                      'description_packet_sha256': hashlib.sha256(json.dumps(
                          project_context.get('relevant_public_descriptions'), sort_keys=True).encode()).hexdigest()},
                  'dependency_prompt_probe': {'verified': captured['verified'], 'fingerprints_checked': len(fingerprints),
                                              'context_truncated': dependencies.get('truncated', False)},
                  'declared_plan_probe': declared_probe,
                  'provided_relation_probe': provided_probe,
                  'provided_completion_probe': completion_probe,
                  'dbt_parse_output': (parsed.stdout + parsed.stderr)[-2500:], 'profile': args.profile,
                  'official_gold_self_match': self_match['success'],
                  'project_state': parse_state,
                  'ready_for_model': parse_state in {'parsed', 'task_missing_models', 'task_public_metadata_error'} and self_match['success'],
                  'sources': config['sources'], 'harness_sources': config['harness_sources'],
                  'module_generation_policy': config['module_generation_policy'],
                  'scorer_timeout_seconds': args.scorer_timeout_seconds,
                  'project_request_timeout_seconds': args.project_request_timeout_seconds,
                  'public_input_hashes': public_hashes}
        write(args.output / 'preflight.json', report)
        phase('closed')
        print(json.dumps({key: value for key, value in report.items()
                          if key not in {'sources', 'harness_sources', 'dbt_parse_output', 'data_bridge', 'workspace_preparation', 'public_input_hashes'}}))
        return
    if not os.environ.get('BIRD_API_BASE') or not os.environ.get('BIRD_API_KEY'):
        raise SystemExit('Existing authorized gateway credentials are required.')
    if (proof.get('sources') != config['sources'] or proof.get('harness_sources') != config['harness_sources']
            or proof.get('public_input_hashes') != public_hashes):
        raise SystemExit('Product, harness or public input changed after preflight; repeat the offline gate.')
    if proof.get('module_generation_policy') != config['module_generation_policy']:
        raise SystemExit('Generation policy differs from the offline preflight configuration.')
    if proof.get('scorer_timeout_seconds') != args.scorer_timeout_seconds:
        raise SystemExit('Scorer protection differs from the offline preflight configuration.')
    if proof.get('gold_self_match_timeout_seconds') != args.gold_self_match_timeout_seconds:
        raise SystemExit('Offline reference self-test protection differs from the preflight configuration.')
    if proof.get('project_request_timeout_seconds') != args.project_request_timeout_seconds:
        raise SystemExit('Project transport protection differs from the offline preflight configuration.')
    if proof.get('scorer_policy') != config['scorer_policy']:
        raise SystemExit('Scoring connection policy differs from the offline preflight configuration.')
    if proof.get('transport_failure_policy') != config['transport_failure_policy']:
        raise SystemExit('Transport failure policy differs from the offline preflight configuration.')
    module_spec = importlib.util.spec_from_file_location('module_trial_journal', Path(__file__).with_name('run_extraction_baseline.py'))
    journal = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(journal)
    journal._task_key = args.profile + '/' + args.task_id
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false')
    initialize_journal(journal, args, source)
    # Import only after activating the immutable source root.
    from extraction.spider2_dbt.runner import run_tasks, write_submission_metadata
    from extraction.spider2_dbt.score import score_submission_isolated
    generator = configured_generator(args, source, api_base=os.environ['BIRD_API_BASE'], api_key=os.environ['BIRD_API_KEY'])
    generator.runtime_metadata['module_generation_policy'] = config['module_generation_policy']
    if proof.get('project_state') != 'parsed':
        generator.runtime_metadata['initial_public_project_diagnostic'] = {
            'state': proof.get('project_state'), 'dbt_parse_output': proof.get('dbt_parse_output', '')}
    no_model_baseline = proof.get('pipeline') == 'provided_input_database_reuse_baseline'
    budget = install_budget(0 if no_model_baseline else args.max_model_steps, generator, args.output,
                            native_output_limit=args.module_max_output_tokens)
    generator.request_budget_state = budget
    submission = args.output / 'submission'
    records = run_tasks(data_path=root / 'examples/spider2-dbt.jsonl', spider2_dbt_root=root,
        task_ids=[args.task_id], generator=generator, output_path=args.output / 'records.jsonl',
        run_id='paired-module-r1', submission_dir=submission, resume=False, max_infra_retries=0)
    write_submission_metadata(records, submission)
    score = score_submission_isolated(spider2_dbt_root=root, submission_dir=submission,
                                     candidate_timeout_seconds=args.scorer_timeout_seconds)
    events = [json.loads(line) for file in (args.output / 'usage-ledger').glob('*.jsonl')
              for line in file.read_text().splitlines() if line.strip()]
    usage = Counter()
    for event in events:
        row = event.get('usage') or {}
        usage['input'] += int(row.get('prompt_tokens') or row.get('input_tokens') or 0)
        usage['output'] += int(row.get('completion_tokens') or row.get('output_tokens') or 0)
        usage['cached_input'] += int((row.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    write(args.output / 'summary.json', {'profile': args.profile, 'task_id': args.task_id,
        'score': score, 'request_budget': budget, 'requests': len(events),
        'errors': sum(event.get('http_status') != 200 for event in events), 'usage': dict(usage),
        'unknown_usage': sum(not event.get('usage_known') for event in events),
        'module_calls': len(generator.module_calls), 'record': records[0].to_dict(), 'estimated_cost_usd': None})
    print(json.dumps({'profile': args.profile, 'task': args.task_id, 'requests': len(events),
                      'module_calls': len(generator.module_calls), 'score': score}))


if __name__ == '__main__':
    main()
