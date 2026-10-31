"""Two real Entry generations over verified public ancestors, never a cohort union."""

import argparse
from copy import deepcopy
import json
from pathlib import Path
import shutil
from unittest.mock import patch
import zipfile

import duckdb

import prepare_worklist_validation as prep
import probe_public_ancestor_entry as ancestor
import probe_projection_entry as bounded
from audit_public_output_constraints import verified_summary
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.runner import OurDbtGenerator
from extraction.spider2_dbt.score import score_submission_isolated


OUTPUT = prep.ROOT / 'runs/spider33_20261026/airport_ancestor_entry_r3'
INPUT = prep.ROOT / 'runs/spider33_20261026/airport_declared_ancestor_build_r2'
PUBLIC = prep.ROOT / 'external/spider2-upstream/spider2-dbt'
TASK = 'airport001'
ARMS = ('distances', 'arrivals')


def configure():
    ancestor.OUTPUT = OUTPUT
    bounded.OUTPUT, bounded.TASK = OUTPUT, TASK
    bounded.REPORT_KIND = 'two_missing_models_public_ancestor_candidate_not_fresh_cohort_accuracy'
    bounded.ARMS, bounded.TOTAL_LIMIT, bounded.PER_ARM_LIMIT = ARMS, 2, 1
    bounded.generator = lambda arm, base='http://offline.invalid/v1', key='unused': ancestor.AncestorModule(arm, base, key)


def prepare():
    if OUTPUT.exists():
        raise ValueError('Use a fresh diagnostic, never overwrite prior attempts.')
    report = prep.read(INPUT / 'report.json')
    if (report['status'] != 'prepared' or report['task_id'] != TASK
            or not report['original_public_files_unchanged'] or report['missing_model_generated']
            or report['original_relations_unchanged'] != 2):
        raise ValueError('Complete unchanged public-ancestor proof required.')
    outputs = {'fct_airports__malaysia_distances_km': 'distances', 'fct_arrivals__malaysia_summary': 'arrivals'}
    if set(report['missing_models']) != set(outputs):
        raise ValueError('Both missing target models must be regenerated.')
    manifest = prep.read(INPUT / 'project/target/manifest.json')
    bindings = {manifest['nodes'][identity]['name']: (
        manifest['nodes'][identity]['schema'], manifest['nodes'][identity].get('alias') or manifest['nodes'][identity]['name'])
        for identity in report['declared_roots']}
    specs = [{key: row[key] for key in ('name', 'type', 'connection_config')} for row in report['inputs']]
    for row in report['inputs']:
        if prep.digest(Path(row['connection_config']['file_path'])) != row['sha256']:
            raise ValueError('Public ancestor export changed.')
    closed = prep.read(prep.ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json')
    job = next(row for row in closed['jobs'] if row['task_id'] == TASK)
    summary_path = verified_summary(job)
    summary = prep.read(summary_path)
    jobs = {}
    for call in summary['record']['metadata']['extraction_module_calls']:
        name = Path(call['model_path'].replace('\\', '/')).stem
        if name not in outputs or outputs[name] in jobs:
            continue
        source = summary_path.parent / 'module-artifacts' / call['module_request']['snapshot_path']
        if prep.digest(source) != call['module_request']['sha256']:
            raise ValueError('Captured public request changed.')
        packet = prep.read(source)
        context = json.loads(packet['semantic_context'])
        if context['untrusted_sql_proposal'] is not None:
            raise ValueError('No historical answer draft may be reused.')
        context['source_bindings'] = bindings
        context['provided_upstream_inputs'] = list(bindings)
        context['public_ancestor_scope'] = (
            'Already computed inputs from unchanged public upstream SQL. Their schema and values are '
            'available; use their existing transformations instead of guessing raw-source mappings. '
            'These are not the missing target outputs or guaranteed business correctness. '
            'Implement and verify this model against its public contract.')
        jobs[outputs[name]] = {**packet, 'model_path': packet['model_path'].replace('\\', '/'),
                              'semantic_context': json.dumps(context, ensure_ascii=False)}
    if set(jobs) != set(ARMS):
        raise ValueError('Both public model requests required.')
    OUTPUT.mkdir(parents=True)
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == TASK)
    plan = {'jobs': jobs, 'specs': specs, 'bindings': bindings, 'objective': task.instruction,
            'arguments': {}, 'preparations': {arm: {} for arm in ARMS},
            'input_proof_sha256': prep.digest(INPUT / 'report.json')}
    prep.write(OUTPUT / 'plan.json', plan)
    for arm in ARMS:
        workspace = OUTPUT / arm / 'workspace'
        workspace.mkdir(parents=True)
        captured = []
        def capture(self, messages, **kwargs):
            captured.append({'messages': deepcopy(messages), **kwargs})
            raise ancestor.PromptCaptured()
        with (patch('requests.sessions.Session.request', side_effect=AssertionError('Offline preflight forbids HTTP')),
              patch.object(OpenAISQLAgent, '_chat', capture)):
            try:
                ancestor.AncestorModule(arm)._write(workspace, {})
            except ancestor.PromptCaptured:
                pass
        if len(captured) != 1 or 'Schema context JSON:' not in captured[0]['messages'][1]['content']:
            raise ValueError('Actual Entry prompt gate failed.')
        prep.write(OUTPUT / arm / 'offline_prompt.json', captured[0])
    database, = (INPUT / 'project').glob('*.duckdb')
    prep.write(OUTPUT / 'ancestor_database_receipt.json', {'path': str(database), 'sha256': prep.digest(database),
        'manifest_sha256': prep.digest(INPUT / 'project/target/manifest.json'),
        'run_results_sha256': prep.digest(INPUT / 'project/target/run_results.json')})
    files = set((prep.ROOT / 'src/tableflow/extraction').rglob('*.py'))
    files.update((prep.ROOT / 'src/tableflow/core').rglob('*.py'))
    files.update((prep.ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    files.update([Path(__file__), Path(ancestor.__file__), Path(bounded.__file__), INPUT / 'report.json', database])
    files.update(prep.SCRIPTS / name for name in (
        'run_extraction_baseline.py', 'run_spider2_module_trial.py', 'run_spider2_module_paired.py'))
    files.add(Path(__file__).parent / 'small_diagnostic_permission.json')
    files.update(INPUT.glob('*.parquet'))
    hashes = {path.relative_to(prep.ROOT).as_posix(): prep.digest(path) for path in files}
    with zipfile.ZipFile(OUTPUT / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(prep.ROOT / name, name)
    frozen = {path.relative_to(OUTPUT).as_posix(): prep.digest(path) for path in OUTPUT.rglob('*') if path.is_file()}
    prep.write(OUTPUT / 'manifest.json', {'kind': bounded.REPORT_KIND, 'arms': list(ARMS),
        'total_request_limit': 2, 'request_limit_per_arm': 1, 'observed_spend_stop_usd': 1,
        'scoped_intent_followup_not_part_of_previous_pair': False, 'automatic_retries': False,
        'historical_scores_merged': False, 'quality_improvement_verified': False,
        'permission_question_id': 'call_ff887a59b7a0451f8cba51bbf733ea15',
        'revision_axis': 'Generic nullable-Boolean source evidence; public ancestors and call limits unchanged.',
        'scope': 'Two complementary model outputs of one new candidate, not a paired comparison or cohort result.',
        'runtime_sha256': hashes, 'frozen_sha256': frozen})
    print(json.dumps({'state': 'offline_ready', 'model_calls': 0, 'actual_call_limit': 2, 'inputs': len(specs)}))


def score():
    if not (OUTPUT / 'closed.json').exists() or (OUTPUT / 'local_build').exists():
        raise ValueError('One closed component run before one local scoring attempt required.')
    records = [prep.read(OUTPUT / arm / 'result.json') for arm in ARMS]
    if any(not row.get('success') or not row.get('result', {}).get('written_sql') for row in records):
        raise ValueError('Both new outputs required, never reuse a historical successful target.')
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == TASK)
    destination = OUTPUT / 'local_build'
    workspace = materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=destination / 'project')
    receipt = prep.read(OUTPUT / 'ancestor_database_receipt.json')
    source = Path(receipt['path'])
    if prep.digest(source) != receipt['sha256']:
        raise ValueError('Ancestor database changed.')
    shutil.copy2(source, workspace / source.name)
    for row in records:
        result = row['result']
        target = workspace / result['model_path']
        if not target.resolve().is_relative_to(workspace.resolve()):
            raise ValueError('Generated target escaped workspace.')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(result['written_sql'], encoding='utf-8')
    executor = OurDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable=str(prep.ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Local build/scoring forbids HTTP')):
        built = executor._run_dbt(workspace, {'command': 'run', 'options': ['--select', *[
            Path(row['result']['model_path']).stem for row in records]]})
        prep.write(destination / 'build.json', built)
        if not built['validation_success']:
            prep.write(destination / 'report.json', {'status': 'build_failed', 'model_calls': 0})
            return
        submission = destination / 'submission'
        target = submission / TASK / source.name
        target.parent.mkdir(parents=True)
        shutil.copy2(workspace / source.name, target)
        metadata = {'instance_id': TASK, 'answer_type': 'file', 'answer_or_path': source.name}
        (submission / 'results_metadata.jsonl').write_text(json.dumps(metadata) + '\n', encoding='utf-8')
        scored = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=submission, candidate_timeout_seconds=360)
    result = {'kind': bounded.REPORT_KIND, 'model_calls': 0, 'api_cost_usd': 0, 'score': scored,
              'submission_sha256': prep.digest(target), 'historical_target_outputs_reused': False}
    prep.write(destination / 'report.json', result)
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--prepare', action='store_true')
    action.add_argument('--run-models', action='store_true')
    action.add_argument('--score', action='store_true')
    args = parser.parse_args()
    configure()
    prepare() if args.prepare else bounded.run() if args.run_models else score()
