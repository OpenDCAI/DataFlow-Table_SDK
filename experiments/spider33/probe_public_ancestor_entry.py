"""Two bounded real Entry calls on verified public ancestors, not a cohort."""

import argparse
from copy import deepcopy
import inspect
import json
from pathlib import Path
import shutil
import sys
from unittest.mock import patch
import zipfile

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
import probe_projection_entry as bounded
from extraction.spider2_dbt.module_adapter import physical_sql, semantic_documentation
from extraction.spider2_dbt.public_docs import public_documentation_blocks
from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

OUTPUT = ROOT / 'runs/spider33_20261025/public_ancestor_entry_r1'
INPUT = ROOT / 'runs/spider33_20261025/public_ancestor_inputs_google_play_r2'
HISTORY = ROOT / 'runs/spider33_20261024/model_scope_transfer_google_play_r1/trials/contract_first'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
ARMS = ('country', 'device')


class PromptCaptured(Exception):
    pass


class AncestorModule:
    def __init__(self, arm, base='http://offline.invalid/v1', key='unused'):
        self.arm, self.base, self.key = arm, base, key
        self.runtime_metadata, self.module_calls = {}, []

    def _write(self, workspace, arguments):
        plan = bounded.read(OUTPUT / 'plan.json')
        job = plan['jobs'][self.arm]
        entry = ExtractionEntry(model_name='claude-sonnet-5', fast_model_name='claude-sonnet-5',
            fast_api_base=self.base, fast_api_key=self.key, pipeline_mode='hybrid', repair_mode='evidence_v2',
            fast_context_mode='format_adaptive', fast_request_timeout_seconds=180, fast_max_output_tokens=8192,
            fast_column_alignment=True, fast_role_bridge=True, fast_singular_grain=True, fast_descriptive_binding=True)
        result = entry.extract(question=job['question'], datasource_specs=plan['specs'],
            required_columns=job['required_columns'], semantic_context=job['semantic_context'])
        self.module_calls.append({key: result.get(key) for key in
            ('success', 'last_sql', 'error', 'sql_history', 'llm_usage_history', 'llm_input_tokens', 'llm_output_tokens')})
        output = {'success': bool(result['success']), 'model_path': job['model_path']}
        if result['success']:
            written = physical_sql(result['last_sql'], plan['bindings'])
            file = workspace / job['model_path']
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(written, encoding='utf-8')
            output.update(written_sql=written, row_count=result['query_result_data']['row_count'])
        return output


def configure():
    bounded.OUTPUT, bounded.TASK, bounded.REPORT_KIND = OUTPUT, 'google_play001', 'two_model_public_ancestor_component_not_fresh_task_accuracy'
    bounded.ARMS, bounded.TOTAL_LIMIT, bounded.PER_ARM_LIMIT = ARMS, 2, 1
    bounded.generator = lambda arm, base='http://offline.invalid/v1', key='unused': AncestorModule(arm, base, key)


def prepare():
    if OUTPUT.exists():
        raise ValueError('Use a new diagnostic; do not overwrite old work.')
    inputs = bounded.read(INPUT / 'prepared.json')
    if (inputs['agent_target_values_exported'] or inputs['reference_data_read']
            or not inputs['source_database_unchanged'] or inputs['original_source_relations_unchanged'] != 36):
        raise ValueError('Verified public-only sources required.')
    OUTPUT.mkdir(parents=True)
    context_by_name = {}
    bindings = {row['name']: (row['schema'], row['table']) for row in inputs['sources']}
    for file in sorted((HISTORY / 'module-artifacts/module-requests').glob('*.json')):
        packet = bounded.read(file)
        kind = next(arm for arm in ARMS if packet['model_path'].endswith('__' + arm + '_report.sql'))
        context = json.loads(packet['semantic_context'])
        if context['untrusted_sql_proposal'] is not None:
            raise ValueError('Use model contracts without replayed answer drafts.')
        context['source_bindings'] = bindings
        retrieved = public_documentation_blocks(PUBLIC / 'examples/google_play001',
            semantic_documentation(context['public_model_contract']))
        context['referenced_documentation'] = {**retrieved, 'blocks': [
            {**{key: value for key, value in row.items() if key != 'text'}, 'description': row['text']}
            for row in retrieved.get('blocks', [])]}
        context['provided_upstream_inputs'] = [spec['name'] for spec in inputs['specs']]
        context['public_ancestor_scope'] = (
            'These are already materialized inputs from unchanged public upstream definitions, not final report answers. '
            'Use their observed columns directly; do not recreate their source normalization, NULL handling or staging aggregation. '
            'A public implementation is reference context, not guaranteed business correctness. '
            'Preserve the requested model grain and verify each measure at that grain.')
        context_by_name[kind] = {**packet, 'semantic_context': json.dumps(context, ensure_ascii=False)}
    if set(context_by_name) != set(ARMS):
        raise ValueError('Both target model contracts required.')
    plan = {'jobs': context_by_name, 'specs': inputs['specs'], 'bindings': bindings,
            'objective': 'Generate the country and device reports.', 'arguments': {},
            'preparations': {arm: {} for arm in ARMS}, 'input_proof_sha256': bounded.digest(INPUT / 'prepared.json')}
    bounded.save(OUTPUT / 'plan.json', plan)
    for arm in ARMS:
        workspace = OUTPUT / arm / 'workspace'
        workspace.mkdir(parents=True)
        captured = []
        def capture(self, messages, **kwargs):
            captured.append({'messages': deepcopy(messages), **kwargs})
            raise PromptCaptured()
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preflight forbids APIs')), \
             patch.object(OpenAISQLAgent, '_chat', capture):
            try:
                AncestorModule(arm)._write(workspace, {})
            except PromptCaptured:
                pass
        if len(captured) != 1 or 'Schema context JSON:' not in captured[0]['messages'][1]['content']:
            raise ValueError('Actual Entry native prompt preflight failed.')
        bounded.save(OUTPUT / arm / 'offline_prompt.json', captured[0])
    runtime = set((ROOT / 'src/tableflow/extraction').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update([Path(__file__), Path(inspect.getfile(bounded)), INPUT / 'prepared.json'])
    runtime.update(INPUT.glob('*.parquet'))
    runtime_hashes = {path.relative_to(ROOT).as_posix(): bounded.digest(path) for path in runtime}
    with zipfile.ZipFile(OUTPUT / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for relative in runtime_hashes:
            archive.write(ROOT / relative, relative)
    frozen = {path.relative_to(OUTPUT).as_posix(): bounded.digest(path) for path in OUTPUT.rglob('*') if path.is_file()}
    bounded.save(OUTPUT / 'manifest.json', {
        'kind': bounded.REPORT_KIND, 'arms': ARMS, 'total_request_limit': 2, 'request_limit_per_arm': 1,
        'observed_spend_stop_usd': 1, 'scoped_intent_followup_not_part_of_previous_pair': False,
        'automatic_retries': False, 'historical_scores_merged': False, 'quality_improvement_verified': False,
        'scope': 'One new candidate with two model generations, not two experimental arms or a new full task run.',
        'runtime_sha256': runtime_hashes, 'frozen_sha256': frozen})
    print(json.dumps({'models': 2, 'actual_call_limit': 2, 'inputs': len(inputs['specs']), 'offline_model_calls': 0}))


def score():
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.runner import OurDbtGenerator
    from extraction.spider2_dbt.score import score_submission_isolated
    destination = OUTPUT / 'local_build'
    if destination.exists() or not (OUTPUT / 'closed.json').is_file():
        raise ValueError('One terminal component experiment must precede one local scoring attempt.')
    records = [bounded.read(OUTPUT / arm / 'result.json') for arm in ARMS]
    if any(not row.get('success') or not row.get('result', {}).get('written_sql') for row in records):
        raise ValueError('Both newly generated outputs required; never reuse a historical successful report.')
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == 'google_play001')
    workspace = materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=destination / 'project')
    inputs = bounded.read(INPUT / 'prepared.json')
    source_db = INPUT.parent / 'project_sql_candidates_google_play_r2/caller_draft_with_public_ancestors/project/google_play.duckdb'
    if bounded.digest(source_db) != inputs['source_database_sha256']:
        raise ValueError('Prepared public ancestor database changed.')
    shutil.copy2(source_db, workspace / 'google_play.duckdb')
    with duckdb.connect(str(workspace / 'google_play.duckdb')) as db:
        for name in ('google_play__country_report', 'google_play__device_report'):
            db.execute('drop table if exists "' + name + '"')
    for row in records:
        result = row['result']
        path = workspace / result['model_path']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(result['written_sql'], encoding='utf-8')
    executor = OurDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Local scoring forbids APIs')):
        build = executor._run_dbt(workspace, {'command': 'run', 'options': ['--select',
            'google_play__country_report', 'google_play__device_report']})
        bounded.save(destination / 'build.json', build)
        if not build['validation_success']:
            bounded.save(destination / 'report.json', {'status': 'build_failed', 'build': build, 'model_calls': 0})
            return
        submission = destination / 'submission'
        database = submission / task.instance_id / 'google_play.duckdb'
        database.parent.mkdir(parents=True)
        shutil.copy2(workspace / database.name, database)
        (submission / 'results_metadata.jsonl').write_text(json.dumps({'instance_id': task.instance_id,
            'answer_type': 'file', 'answer_or_path': database.name}) + '\n', encoding='utf-8')
        result = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=submission, candidate_timeout_seconds=360)
    bounded.save(destination / 'report.json', {'kind': 'component_outputs_rebuilt_not_fresh_cohort_accuracy',
        'model_calls': 0, 'api_cost_usd': 0, 'score': result, 'candidate_sha256': bounded.digest(database),
        'historical_successful_target_outputs_reused': False})
    print(json.dumps(result))


if __name__ == '__main__':
    configure()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--score', action='store_true')
    args = parser.parse_args()
    score() if args.score else bounded.run() if args.run_models else prepare()
