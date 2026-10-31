"""Two fixed module pairs; one upstream request per cell, four in total."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import threading
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
CASES = [
    ('tickit002', 'models/marts/sales/fct_listings.sql',
     'runs/spider33_20261022/input_aware_pilot_r1/pilot/tickit002__enhanced/trial'),
    ('marketo001', 'models/intermediate/marketo__email_stats__by_email_template.sql',
     'runs/spider_generalization_20261021_teacher/paired_formal_direct180_r1_remaining/marketo001__enhanced/trial'),
]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str), encoding='utf-8')


def require_complete_replay(manifest):
    flags = ('formal_connector_context_replayed', 'prior_agent_yaml_edits_replayed',
             'formal_untrusted_sql_proposal_context_supplied')
    if not all(manifest.get(flag) is True for flag in flags):
        raise ValueError('Paid dispatch disabled: this fixture does not replay the complete formal connector. '
                         'Existing four-call approval is spent; do not turn this offline preflight into a retry.')


def install_guard(host, output, *, per_cell_limit=1):
    import requests
    if type(per_cell_limit) is not int or per_cell_limit not in {1, 2}:
        raise ValueError('A diagnostic cell may use only one or two upstream requests.')
    original = requests.sessions.Session.request
    lock = threading.Lock()
    state = {'limit': 4, 'used': 0, 'cell': None, 'per_cell': {}, 'blocked': 0,
             'per_cell_limit': per_cell_limit}

    def request(session, method, url, *args, **kwargs):
        if method.upper() == 'POST' and urlparse(url).hostname == host:
            with lock:
                cell = state['cell']
                if (not cell or state['used'] >= 4 or state['per_cell'].get(cell, 0) >= per_cell_limit
                        or not urlparse(url).path.endswith('/chat/completions')):
                    state['blocked'] += 1
                    write(output / 'request_guard.json', state)
                    response = requests.Response()
                    response.status_code = 400
                    response.url = url
                    response.headers['content-type'] = 'application/json'
                    response._content = b'{"error":{"type":"diagnostic_request_limit","message":"No further upstream request authorized for this cell."}}'
                    return response
                state['used'] += 1
                state['per_cell'][cell] = state['per_cell'].get(cell, 0) + 1
                write(output / 'request_guard.json', state)
            # A redirect or transport retry must not multiply one counted dispatch.
            session.get_adapter(url).max_retries = requests.adapters.Retry(total=0)
            kwargs['allow_redirects'] = False
        return original(session, method, url, *args, **kwargs)

    requests.sessions.Session.request = request
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Fresh owned output required; this diagnostic never resumes or retries.')
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
    journal = load('four_call_journal', SCRIPTS / 'run_extraction_baseline.py')
    journal.activate_source_root(str(source))
    from extraction.spider2_dbt.module_adapter import export_sources, model_contract
    from extraction.spider2_dbt.module_context import logical_dependency_context, module_question
    from extraction.spider2_dbt.public_inputs import build_public_input_plan, compile_public_select, _root_variable_values
    from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, inline_logical_inputs, _query
    from tableflow.extraction.core.native_engine import execute_native_sql
    from tableflow.extraction import ExtractionEntry
    import duckdb

    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = {row['instance_id']: row for row in map(json.loads,
        (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())}
    jobs = []
    for task, model_path, trial_path in CASES:
        trial = ROOT / trial_path
        if json.loads((trial / 'summary.json').read_text(encoding='utf-8'))['task_id'] != task:
            raise ValueError('Cached task mismatch')
        proposal = None
        for line in (trial / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines():
            decision = json.loads(line)['decision']
            values = decision.get('arguments') or {}
            if decision['action'] == 'write_file' and values.get('path', '').replace('\\', '/') == model_path:
                proposal = values['content']
                break
            if ((decision['action'] == 'write_file' and values.get('path', '').endswith('dbt_project.yml'))
                    or (decision['action'] == 'run_dbt' and any(str(v) == '--vars' or str(v).startswith('--vars=')
                        for v in values.get('options') or []))):
                raise ValueError('Cached plan has unknown variable overrides')
        if proposal is None:
            raise ValueError('No cached caller plan')
        workspace = benchmark / 'examples' / task
        specs, bindings, _ = export_sources(workspace, output / task / 'physical_inputs')
        context = logical_dependency_context(workspace, proposal, bindings, cli_vars={})
        plan = build_public_input_plan(proposal, bindings, context)
        if plan['status'] != 'ready':
            raise ValueError('Unsupported input plan: ' + plan['reason'])
        prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
            cache_directory=output / task / 'logical_inputs', timeout_seconds=60)
        if prepared['status'] != 'prepared':
            raise ValueError('Input preparation failed: ' + prepared['reason'])
        parsed, _ = _query(compile_public_select(proposal, bindings, context['public_sources'],
            relation_variables=_root_variable_values(context)))
        contract = model_contract(workspace, workspace / model_path)
        declared_columns = [row['name'] for row in contract.get('columns') or []
                            if isinstance(row, dict) and row.get('name')]
        columns = declared_columns or [name for name in parsed.named_selects if name and name != '*']
        jobs.append({'task': task, 'model_path': model_path, 'plan': plan, 'prepared': prepared,
            'specs': specs, 'columns': columns, 'contract': contract,
            'question': module_question(tasks[task]['instruction'], model_path, contract),
            'proposal_sha256': hashlib.sha256(proposal.encode()).hexdigest()})

    runtime = set(source.rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update([Path(__file__), SCRIPTS / 'run_extraction_baseline.py', ROOT / 'src/tableflow/__init__.py'])
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(runtime)}
    write(output / 'runtime_lock.json', hashes)
    manifest = {'diagnostic_only': True, 'official_spider_score': None,
        'source_plans_reused': True, 'cached_downstream_sql_not_model_input': True,
        'maximum_upstream_requests': 4, 'per_cell_limit': 1, 'automatic_retries': False,
        'treatment': 'Public logical upstream relations instead of raw source inputs; no contract enforcement.',
        'not_a_fresh_project_agent_or_formal_accuracy': True,
        'formal_connector_context_replayed': False,
        'prior_agent_yaml_edits_replayed': False,
        'formal_untrusted_sql_proposal_context_supplied': False,
        'cases': [{key: job[key] for key in ('task', 'model_path', 'columns', 'proposal_sha256')} for job in jobs]}
    write(output / 'experiment_manifest.json', manifest)
    if not args.run_models:
        print(json.dumps({'state': 'module_fixture_only_not_formal_replay', 'paid_dispatch_ready': False,
                          'model_requests': 0, 'cases': manifest['cases']}))
        return

    require_complete_replay(manifest)
    runpy.run_path(str(ROOT / 'config.local.py'))
    quota = load('four_call_quota', SCRIPTS / 'run_spider2_module_paired.py')

    def snapshot():
        value = quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        journal.append_json(output / 'quota_checks.jsonl', {
            'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': value})
        return value

    initial = snapshot()
    if initial['total_available'] < 25000000:
        raise SystemExit('Account reserve reached; no model request made.')
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
    # Extraction was already activated before offline preparation, so no second activation.
    journal.initialize('claude-sonnet-5', str(output), 'format_adaptive')
    state = install_guard(urlparse(os.environ['BIRD_API_BASE']).hostname, output)
    results = []
    try:
        for job in jobs:
            for arm in ('all', 'logical'):
                cell = job['task'] + '__' + arm
                (output / cell).mkdir(parents=True, exist_ok=True)
                state['cell'] = cell
                journal._task_key = cell
                started = time.monotonic()
                prepared = job['prepared']
                context = {'public_model_contract': job['contract'], 'output_signature': job['columns']}
                if arm == 'logical':
                    context.update(provided_upstream_inputs=job['plan']['requested_inputs'],
                        description='These are already computed public upstream relations. Their populations and '
                        'filters are part of the input semantics. Use their physical aliases rather than '
                        'reconstructing broader raw tables. No reference answer is provided.')
                entry = ExtractionEntry(model_name='claude-sonnet-5', fast_model_name='claude-sonnet-5',
                    base_savedir=str(output / cell / 'sdk'), pipeline_mode='hybrid', max_turns=1,
                    fast_api_base=os.environ['BIRD_API_BASE'], fast_api_key=os.environ['BIRD_API_KEY'],
                    fast_context_mode='format_adaptive', fast_request_timeout_seconds=180,
                    fast_max_output_tokens=8192, repair_mode='evidence_v2', fast_column_alignment=True,
                    fast_role_bridge=True, fast_singular_grain=True, fast_descriptive_binding=True,
                    fast_candidate_mode='off')
                row = {'cell': cell, 'official_score': None, 'diagnostic_only': True}
                try:
                    result = entry.extract(question=job['question'],
                        datasource_specs=prepared['preferred_datasources'] if arm == 'logical' else job['specs'],
                        required_columns=job['columns'] or None, semantic_context=json.dumps(context))
                    row.update(success=bool(result.get('success')), generation_success=bool(result.get('success')),
                        error=result.get('error'), sql=result.get('last_sql'),
                        input_tokens=result.get('llm_input_tokens'), output_tokens=result.get('llm_output_tokens'))
                    if row['success']:
                        query = result['last_sql']
                        specs = prepared['preferred_datasources'] if arm == 'logical' else job['specs']
                        frame = execute_native_sql(specs, query)
                        row.update(rows=len(frame), columns=list(frame.columns))
                        frame.to_parquet(output / cell / 'candidate.parquet', index=False)
                        if arm == 'logical':
                            expanded_sql = inline_logical_inputs(query, prepared.get('prepared_definitions') or [])
                            expanded = execute_native_sql(job['specs'], expanded_sql)
                            with duckdb.connect(config={'threads': '1'}) as db:
                                db.register('prepared', frame)
                                db.register('expanded', expanded)
                                mismatch = db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL '
                                    'SELECT * FROM expanded) UNION ALL (SELECT * FROM expanded EXCEPT ALL '
                                    'SELECT * FROM prepared)) diff').fetchone()[0]
                            row.update(expanded_sql=expanded_sql, expansion_bag_mismatches=mismatch)
                        # Diagnostic observation only; never feed this back or silently filter rows.
                        row['output_null_counts'] = {str(c): int(frame[c].isna().sum()) for c in frame.columns}
                except Exception as exc:
                    row.update(success=False, error_type=type(exc).__name__, error=str(exc)[:1200])
                row.update(elapsed_seconds=time.monotonic() - started,
                    upstream_requests=state['per_cell'].get(cell, 0))
                results.append(row)
                write(output / cell / 'report.json', row)
                write(output / 'report.json', {'manifest': manifest, 'request_budget': state, 'results': results})
                print(json.dumps({key: row.get(key) for key in ('cell', 'success', 'rows', 'upstream_requests',
                    'elapsed_seconds', 'error_type')}), flush=True)
    finally:
        state['cell'] = None
        report = {'manifest': manifest, 'request_budget': state, 'results': results,
            'runtime_unchanged': all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest
                                     for path, digest in hashes.items())}
        write(output / 'report.json', report)
        try:
            final = snapshot()
            report.update(observed_account_delta_usd=(initial['total_available'] - final['total_available']) / 500000,
                remaining_account_usd=final['total_available'] / 500000)
        except Exception as exc:
            report['final_account_error'] = type(exc).__name__
        write(output / 'request_guard.json', state)
        write(output / 'report.json', report)
        print(json.dumps({key: report.get(key) for key in ('request_budget', 'runtime_unchanged',
            'observed_account_delta_usd', 'remaining_account_usd')}), flush=True)


if __name__ == '__main__':
    main()
