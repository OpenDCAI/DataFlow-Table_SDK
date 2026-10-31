"""Zero-model replacement smoke gate; full source export, bounded dummy inputs."""

import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import diagnose_four_calls as helpers


ROOT = helpers.ROOT


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def verify_files(root, hashes):
    for name, expected in hashes.items():
        file = (root / name).resolve()
        if not file.is_relative_to(root.resolve()) or not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != expected:
            raise ValueError('Input/runtime hash changed: ' + name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if not cohort.is_relative_to(ROOT) or not output.is_relative_to(cohort) or output.exists():
        raise SystemExit('A fresh proof inside the original cohort is required.')
    manifest = read(cohort / 'experiment_manifest.json')
    if args.task_id not in manifest['task_ids'] or manifest.get('module_policy') != 'input_catalog':
        raise SystemExit('Only an existing declared catalog-cohort task is eligible.')
    base = cohort / 'cohort' / (args.task_id + '__enhanced')
    if (base / 'trial').exists():
        raise SystemExit('A paid trial exists; never retry or overwrite its preparation.')
    config = read(base / 'preflight/trial_config.json')
    source = Path(config['source_root']).resolve()
    if source != cohort / 'frozen_source' or not config['preflight_only']:
        raise SystemExit('The original frozen preflight configuration is required.')
    verify_files(ROOT, manifest['runtime_hashes'])
    verify_files(source, config['sources'])
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    verify_files(root / 'examples' / args.task_id, config['public_input_hashes'])
    output.mkdir(parents=True)
    shutil.copy2(__file__, output / 'validator.py')
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
    journal = helpers.load('bounded_gate_isolation', helpers.SCRIPTS / 'run_extraction_baseline.py')
    journal.activate_source_root(str(source))
    trial = helpers.load('bounded_gate_functions', helpers.SCRIPTS / 'run_spider2_module_trial.py')
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.module_adapter import (prepare_module_workspace, export_sources,
        public_project_context, model_contract, semantic_documentation)
    from extraction.spider2_dbt.module_context import logical_dependency_context, module_documentation
    from extraction.spider2_dbt.public_docs import public_documentation_blocks
    from extraction.spider2_dbt.score import _load_matcher
    from tableflow.extraction import ExtractionEntry, prepare_input_catalog
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
    from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
    if Path(inspect.getfile(ExtractionEntry)).resolve() != source / 'tableflow/extraction/extraction_entry.py':
        raise ValueError('Wrong product source loaded.')
    task = next(task for task in load_tasks(root / 'examples/spider2-dbt.jsonl') if task.instance_id == args.task_id)
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline gate forbids network')):
        gold = next(row for row in map(json.loads, (root / 'evaluation_suite/gold/spider2_eval.jsonl').read_text().splitlines())
                    if row['instance_id'] == args.task_id)['evaluation']
        gold = gold if isinstance(gold, list) else [gold]
        matcher = _load_matcher(root)
        self_match = False
        for evaluation in gold:
            parameters = {**evaluation['parameters']}
            parameters['gold'] = str(root / 'evaluation_suite/gold' / args.task_id / parameters['gold'])
            self_match = self_match or bool(matcher(parameters['gold'], **parameters))
        if not self_match:
            raise ValueError('Official gold self-match failed.')
        with tempfile.TemporaryDirectory(prefix='owned-smoke-', dir=output) as folder:
            directory = Path(folder).resolve()
            assert directory.is_relative_to(output)
            workspace = materialize_public_workspace(task, spider2_dbt_root=root, workspace=directory / 'project')
            preparation = prepare_module_workspace(workspace)
            public = public_project_context(workspace, preparation, objective=task.instruction, context_mode='input_aware')
            specs, bindings, evidence = export_sources(workspace, directory / 'physical')
            available = [spec for spec, row in zip(specs, evidence) if row['rows'] > 0] or specs
            primary = '__tf_public_input_probe'
            while primary in bindings:
                primary += '_'
            alternative = primary + '_alternative'
            while alternative in bindings:
                alternative += '_'
            definition = 'SELECT * FROM "' + available[0]['name'].replace('"', '""') + '" LIMIT 1'
            prepared = prepare_input_catalog(specs, [{'name': primary, 'sql': definition},
                {'name': alternative, 'sql': definition}], [primary], candidate_inputs=[alternative],
                cache_directory=directory / 'logical')
            if prepared['status'] != 'prepared':
                raise ValueError('Primary smoke preparation failed.')
            dependencies, proposal, contract, blocks = {}, '', {}, {}
            for file in sorted((workspace / 'models').rglob('*.sql')):
                candidate = file.read_text(encoding='utf-8', errors='replace')
                dependency = logical_dependency_context(workspace, candidate, bindings)
                candidate_contract = model_contract(workspace, file)
                candidate_blocks = public_documentation_blocks(workspace, semantic_documentation(candidate_contract))
                if dependency or candidate_blocks.get('blocks'):
                    dependencies, proposal, contract, blocks = dependency, candidate, candidate_contract, candidate_blocks
                    break
            documentation = module_documentation(contract, bindings, proposal, dependencies, documentation_blocks=blocks)
            fingerprints = [row['sha256'] for row in dependencies.get('definitions', [])
                + dependencies.get('public_macros', []) + dependencies.get('public_unparsed_metadata', [])
                + blocks.get('blocks', [])]
            captured = []
            sql = 'SELECT * FROM "' + primary + '" LIMIT 1'

            def offline_chat(messages, *unused, **kwargs):
                if not all(digest in json.dumps(messages, ensure_ascii=False) for digest in fingerprints):
                    raise AssertionError('Public context did not reach the native request.')
                captured.append(True)
                return {'content': json.dumps({'sql': sql}), 'usage': {}}

            async def deny_repair(*unused, **kwargs):
                raise AssertionError('No offline SDK fallback allowed.')

            entry = ExtractionEntry(model_name='offline', fast_model_name='offline',
                fast_api_base='http://offline.invalid/v1', fast_api_key='offline', pipeline_mode='hybrid',
                repair_mode='evidence_v2', fast_context_mode='format_adaptive', fast_column_alignment=True,
                fast_role_bridge=True, fast_singular_grain=True, fast_descriptive_binding=True)
            with patch.object(OpenAISQLAgent, '_chat', side_effect=offline_chat), \
                    patch.object(ClaudeSQLAgent, 'run', new=deny_repair), \
                    patch.object(ClaudeRepairAgent, 'run', new=deny_repair):
                result = entry.extract(question='Preview one available physical source row.',
                    datasource_specs=prepared['preferred_datasources'], semantic_context=documentation)
            if not result.get('success') or not captured:
                raise ValueError('Actual Entry execution failed.')
            controller = read(cohort / 'cohort/controller_config.json')
            parsed = subprocess.run([controller['dbt_executable'], 'parse', '--project-dir', str(workspace),
                '--profiles-dir', str(workspace), '--no-version-check'], cwd=workspace,
                env={**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false', 'PYTHONUTF8': '1'},
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
            state = trial.classify_parse(parsed.returncode, parsed.stdout + parsed.stderr, workspace=workspace)
    verify_files(ROOT, manifest['runtime_hashes'])
    report = {key: config[key] for key in ('profile', 'task_id', 'sources', 'harness_sources',
        'module_generation_policy', 'scorer_timeout_seconds', 'project_request_timeout_seconds',
        'scorer_policy', 'public_input_hashes')}
    report.update(model_calls=0, ready_for_model=state in {'parsed', 'task_missing_models', 'task_public_metadata_error'},
        official_gold_self_match=self_match, project_state=state,
        dbt_parse_output=(parsed.stdout + parsed.stderr)[-2500:], data_bridge=evidence,
        actual_entry_file=str(inspect.getfile(ExtractionEntry)), real_entry_offline_execution_success=True,
        dependency_prompt_probe={'verified': bool(captured), 'fingerprints_checked': len(fingerprints)},
        public_context_mode=public['context_mode'],
        input_scope_probe={'synthetic_definition_sql': definition, 'roundtrip': prepared['evidence'],
                           'input_catalog': prepared['input_catalog'], 'smoke_row_limit': 1},
        validator_sha256=hashlib.sha256((output / 'validator.py').read_bytes()).hexdigest(),
        scope='Full physical export/equivalence; bounded synthetic interface probe ONLY. Actual task inputs and answers remain full-size.')
    (output / 'preflight.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('ready_for_model', 'model_calls', 'task_id',
        'official_gold_self_match', 'project_state', 'real_entry_offline_execution_success', 'dependency_prompt_probe')}))


if __name__ == '__main__':
    main()
