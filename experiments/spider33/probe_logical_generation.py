"""At most two real model calls using a cached caller signature, not a new score."""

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
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--trial-directory', type=Path, required=True)
    parser.add_argument('--model-path', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a fresh probe directory; no automatic paid retries.')
    source = output / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runpy.run_path(str(ROOT / 'config.local.py'))
    queue = load('logical_generation_quota', SCRIPTS / 'run_spider2_module_paired.py')

    def snapshot():
        result = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        with (output / 'quota_checks.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps({'checked_utc': datetime.now(timezone.utc).isoformat(), 'quota': result}) + '\n')
        return result

    initial = snapshot()
    if initial['total_available'] < 25000000:
        raise SystemExit('Account reserve reached; no model request made.')
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
    journal = load('logical_generation_journal', SCRIPTS / 'run_extraction_baseline.py')
    journal.initialize('claude-sonnet-5', str(output), 'format_adaptive', str(source))
    sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
    from extraction.spider2_dbt.module_adapter import export_sources, model_contract
    from extraction.spider2_dbt.module_context import logical_dependency_context, module_question
    from extraction.spider2_dbt.public_inputs import build_public_input_plan, compile_public_select
    from tableflow.extraction import ExtractionEntry
    from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, inline_logical_inputs, _query
    from tableflow.extraction.core.native_engine import execute_native_sql
    import duckdb
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = {row['instance_id']: row for row in map(json.loads,
        (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())}
    if args.task_id not in tasks:
        raise SystemExit('Unknown public task; no model request made.')
    saved = json.loads((args.trial_directory / 'summary.json').read_text(encoding='utf-8'))
    if saved['task_id'] != args.task_id:
        raise SystemExit('Cached caller signature belongs to another task.')
    proposals = []
    for line in (args.trial_directory / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines():
        decision = json.loads(line)['decision']
        if (decision['action'] == 'write_file' and decision['arguments'].get('path', '').replace('\\', '/')
                == args.model_path.replace('\\', '/')):
            proposals.append(decision['arguments']['content'])
    if not proposals:
        raise SystemExit('Missing cached caller signature; no model request made.')
    workspace = benchmark / 'examples' / args.task_id
    specs, bindings, _ = export_sources(workspace, output / 'physical_inputs')
    context = logical_dependency_context(workspace, proposals[0], bindings)
    plan = build_public_input_plan(proposals[0], bindings, context)
    if plan['status'] != 'ready':
        raise SystemExit('Public input plan is unsupported; no model request made.')
    prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
                                      cache_directory=output / 'logical_inputs', timeout_seconds=60)
    if prepared['status'] != 'prepared':
        raise SystemExit('Logical preparation failed; no model request made: ' + prepared['reason'])
    signature, _ = _query(compile_public_select(proposals[0], bindings, context['public_sources']))
    required = [name for name in signature.named_selects if name and name != '*']
    contract = model_contract(workspace, workspace / args.model_path)
    trial = load('logical_generation_budget', SCRIPTS / 'run_spider2_module_trial.py')
    budget = trial.install_budget(2, SimpleNamespace(runtime_metadata={}), output)
    entry = ExtractionEntry(model_name='claude-sonnet-5', fast_model_name='claude-sonnet-5',
        base_savedir=str(output / 'sdk'), pipeline_mode='hybrid', max_turns=2,
        fast_api_base=os.environ['BIRD_API_BASE'], fast_api_key=os.environ['BIRD_API_KEY'],
        fast_context_mode='format_adaptive', fast_request_timeout_seconds=180, fast_max_output_tokens=8192,
        repair_mode='evidence_v2', fast_column_alignment=True, fast_role_bridge=True,
        fast_singular_grain=True, fast_descriptive_binding=True, fast_candidate_mode='off')
    report = {'diagnostic_only': True, 'official_spider_score': None, 'cached_caller_signature_reused': True,
        'caller_downstream_sql_executed': False, 'request_budget': budget, 'required_columns': required,
        'input_names': plan['requested_inputs'], 'input_evidence': prepared['evidence'],
        'source_hashes': {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in source.rglob('*.py')}}
    try:
        result = entry.extract(question=module_question(tasks[args.task_id]['instruction'], args.model_path, contract),
            datasource_specs=prepared['preferred_datasources'], required_columns=required or None,
            semantic_context=json.dumps({'public_model_contract': contract, 'output_signature': required,
                'provided_upstream_inputs': plan['requested_inputs'],
                'description': 'These are already computed public upstream relations. Their populations and '
                               'filters are part of the input semantics. Use these physical aliases rather than '
                               'reconstructing them from broader raw tables. No reference answer is provided.'}))
        report.update(success=bool(result.get('success')), error=result.get('error'), sql=result.get('last_sql'),
                      input_tokens=result.get('llm_input_tokens'), output_tokens=result.get('llm_output_tokens'))
        if result.get('success'):
            query = result['last_sql']
            expanded_sql = inline_logical_inputs(query, prepared.get('prepared_definitions') or [])
            native = execute_native_sql(prepared['preferred_datasources'], query)
            expanded = execute_native_sql(specs, expanded_sql)
            with duckdb.connect(config={'threads': '1'}) as db:
                db.register('prepared', native)
                db.register('expanded', expanded)
                mismatch = db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL SELECT * FROM expanded) '
                    'UNION ALL (SELECT * FROM expanded EXCEPT ALL SELECT * FROM prepared)) diff').fetchone()[0]
            report.update(row_count=len(native), columns=list(native.columns), expansion_bag_mismatches=mismatch,
                          expanded_sql=expanded_sql)
    except Exception as exc:
        report.update(success=False, error_type=type(exc).__name__, error=str(exc)[:1200])
    finally:
        (output / 'report.json').write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
        try:
            final = snapshot()
            report['observed_account_delta_usd'] = (initial['total_available'] - final['total_available']) / 500000
        except Exception as exc:
            report['final_quota_error'] = type(exc).__name__
        (output / 'report.json').write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
    print(json.dumps({key: report.get(key) for key in ('diagnostic_only', 'official_spider_score', 'request_budget',
        'success', 'row_count', 'expansion_bag_mismatches', 'error_type', 'observed_account_delta_usd')}))


if __name__ == '__main__':
    main()
