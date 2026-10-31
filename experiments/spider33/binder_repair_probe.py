"""Replay one observed bad generation; allow ONE paid error-grounded repair."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261022/binder_repair_probe'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    global OUTPUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    OUTPUT = parser.parse_args().output.resolve()
    if OUTPUT.exists():
        raise SystemExit('Probe exists; no automatic paid retry.')
    source = OUTPUT / 'frozen_source'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runpy.run_path(str(ROOT / 'config.local.py'))
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = load('binding_probe_journal', scripts / 'run_extraction_baseline.py')
    os.environ['EXTRACTION_DEV_CAPTURE_COMPLETIONS'] = '1'
    journal.initialize('claude-sonnet-5', str(OUTPUT), 'format_adaptive', str(source))
    sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))
    from extraction.spider2_dbt.module_adapter import export_sources, model_contract, prepare_module_workspace, semantic_documentation
    from extraction.spider2_dbt.module_context import logical_dependency_context, module_documentation, module_question
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.public_docs import public_documentation_blocks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.core.model_output import json_object
    prior = ROOT / 'runs/spider33_20261022/docs_candidate_v6/pilot/hubspot001__enhanced/trial'
    summary = json.loads((prior / 'summary.json').read_text(encoding='utf-8'))
    call = summary['record']['metadata']['extraction_module_calls'][0]
    cached = None
    for file in prior.glob('completion-samples/*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            try:
                body = json_object(json.loads(line)['content'])
            except ValueError:
                continue
            if body.get('sql') and not body.get('decision'):
                cached = body
                break
        if cached:
            break
    assert cached
    proposed = next(json.loads(line)['decision']['arguments']['content']
        for line in (prior / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines()
        if json.loads(line)['decision'].get('action') == 'write_file' and
        json.loads(line)['decision']['arguments'].get('path', '').replace('\\', '/') == call['model_path'].replace('\\', '/'))
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    task = next(task for task in load_tasks(root / 'examples/spider2-dbt.jsonl') if task.instance_id == 'hubspot001')
    budget = load('binding_probe_budget', scripts / 'run_spider2_module_trial.py').install_budget(
        1, SimpleNamespace(runtime_metadata={}), OUTPUT)
    report = {'diagnostic_only': True, 'official_spider_score': None, 'cached_generation_is_not_a_new_run': True,
              'cached_trial': str(prior), 'cached_model_path': call['model_path'], 'request_budget': budget,
              'source_hashes': {file.relative_to(source).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                                for file in source.rglob('*.py')}}
    with tempfile.TemporaryDirectory(prefix='binding-repair-probe-') as directory:
        workspace = materialize_public_workspace(task, spider2_dbt_root=root, workspace=Path(directory) / 'project')
        prepare_module_workspace(workspace)
        specs, bindings, evidence = export_sources(workspace, Path(directory) / 'cache')
        report['source_row_counts_match_saved_trial'] = evidence == call['source_bridge']
        if not report['source_row_counts_match_saved_trial']:
            raise ValueError('Source bridge differs; do not dispatch a paid replay.')
        contract = model_contract(workspace, workspace / call['model_path'].replace('\\', '/'))
        docs = public_documentation_blocks(workspace, semantic_documentation(contract))
        documentation = module_documentation(contract, bindings, proposed,
            logical_dependency_context(workspace, proposed, bindings), documentation_blocks=docs)
        agent = OpenAISQLAgent(ExtractionConfig(model_name='claude-sonnet-5', max_turns=2,
            fast_candidate_mode='adaptive', fast_context_mode='format_adaptive', fast_max_output_tokens=8192,
            fast_column_alignment=True, fast_role_bridge=True, fast_request_timeout_seconds=180),
            api_base=os.environ['BIRD_API_BASE'], api_key=os.environ['BIRD_API_KEY'])
        real_chat, logical_calls = agent._chat, 0
        def replay_then_repair(messages, **kwargs):
            nonlocal logical_calls
            logical_calls += 1
            if logical_calls == 1:
                return {'content': json.dumps(cached), 'usage': {'input_tokens': 0, 'output_tokens': 0,
                        'usage_known': True, 'cached_diagnostic_replay': True}}
            return real_chat(messages, **kwargs)
        agent._chat = replay_then_repair
        try:
            result = agent.run(question=module_question(task.instruction, call['model_path'], contract),
                datasource_specs=specs, required_columns=[row['name'] for row in contract.get('columns') or [] if row.get('name')],
                semantic_context=documentation)
            report.update(success=result['success'], logical_calls=logical_calls,
                sql_history=result.get('sql_history'), final_sql=result.get('last_sql'),
                input_tokens=result.get('llm_input_tokens'), output_tokens=result.get('llm_output_tokens'))
        except Exception as exc:
            report.update(success=False, error_type=type(exc).__name__, logical_calls=logical_calls)
    (OUTPUT / 'report.json').write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
    print(json.dumps({key: report.get(key) for key in (
        'diagnostic_only', 'source_row_counts_match_saved_trial', 'success', 'logical_calls', 'request_budget')}))


if __name__ == '__main__':
    main()
