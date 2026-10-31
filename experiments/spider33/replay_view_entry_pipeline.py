"""Actual Entry/harness replay with frozen model replies; zero live HTTP."""

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sys
from types import MethodType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator, prepare_module_workspace
from extraction.spider2_dbt.runner import run_tasks, _materialization_revision, _snapshot
from extraction.spider2_dbt.score import score_submission_isolated
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
TRIAL = ROOT / 'runs/spider33_20261024/provided_validation_r2/paid_controller/f1001__enhanced/trial'
OUTPUT = ROOT / 'runs/spider33_20261025/view_writeback_entry_replay_r1'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str), encoding='utf-8')


def main():
    if OUTPUT.exists():
        raise ValueError('Do not overwrite an actual-Entry replay.')
    config = read(TRIAL / 'trial_config.json')
    initial = PUBLIC / 'examples/f1001'
    if any(digest(initial / name) != expected for name, expected in config['public_input_hashes'].items()):
        raise ValueError('Initial public inputs changed.')
    calls = read(TRIAL / 'summary.json')['record']['metadata']['extraction_module_calls']
    if len(calls) != 4 or any(not call.get('last_sql') for call in calls):
        raise ValueError('Exactly four captured successful SQL generation replies required.')
    packets = [read(TRIAL / 'module-artifacts' / call['module_request']['snapshot_path']) for call in calls]
    for call, packet in zip(calls, packets):
        if digest(TRIAL / 'module-artifacts' / call['module_request']['snapshot_path']) != call['module_request']['sha256']:
            raise ValueError('Actual recorded API packet changed.')
        if not json.loads(packet['semantic_context']).get('untrusted_sql_proposal'):
            raise ValueError('Actual proposal required; do not invent an outer plan.')
    OUTPUT.mkdir(parents=True)
    save(OUTPUT / 'plan.json', {'kind': 'actual_entry_with_frozen_model_replies_not_new_generation',
        'arms': ['binding_guard_off', 'binding_guard_on'], 'actual_model_calls': 0, 'api_cost_usd': 0,
        'same_recorded_questions_and_sql_replies': True, 'responses': [call['last_sql'] for call in calls],
        'public_input_hashes': config['public_input_hashes']})
    for name in list(os.environ):
        if any(word in name.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN')):
            os.environ.pop(name)
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false', SPIDER2_DBT_SCORER_THREADS='1')
    rows = []
    for arm in ('binding_guard_off', 'binding_guard_on'):
        directory = OUTPUT / arm
        generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
            dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), source_root=ROOT / 'src',
            artifact_dir=directory / 'module-artifacts')

        def replay(self, task, *, workspace):
            self._objective = task.instruction
            self.runtime_metadata['workspace_preparation'] = prepare_module_workspace(workspace)
            self.runtime_metadata['initial_dbt_inputs'] = _materialization_revision(
                _snapshot(workspace, include_databases=False))['inputs']
            history = []
            for packet in packets:
                proposal = json.loads(packet['semantic_context'])['untrusted_sql_proposal']
                response = self._write(workspace, {'path': packet['model_path'], 'content': proposal})
                if not response['success']:
                    raise ValueError('Frozen SQL response failed the actual module path.')
                history.append({'action': 'write_file', 'response': response})
            self.runtime_metadata['pipeline'] = 'actual_entry_frozen_response_replay_not_live_generation'
            self.runtime_metadata['extraction_module_calls'] = self.module_calls
            return 'f1.duckdb', {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0}, history

        generator.run = MethodType(replay, generator)
        responses = [{'content': json.dumps({'sql': call['last_sql']}), 'usage': {}} for call in calls]
        disable = (patch('extraction.spider2_dbt.writeback.protect_model_writeback',
                         side_effect=lambda workspace, path, sql, contract: {'status': 'unchanged', 'sql': sql})
                   if arm == 'binding_guard_off' else nullcontext())
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')), \
             patch.object(OpenAISQLAgent, '_chat', side_effect=responses) as chat, disable:
            records = run_tasks(data_path=PUBLIC / 'examples/spider2-dbt.jsonl', spider2_dbt_root=PUBLIC,
                task_ids=['f1001'], generator=generator, output_path=directory / 'records.jsonl',
                run_id='frozen-response-replay', submission_dir=directory / 'submission', max_infra_retries=0)
        row = {'arm': arm, 'stubbed_generation_replies_consumed': chat.call_count, 'actual_model_calls': 0,
               'error_class': records[0].error_class, 'finalization': records[0].metadata.get('harness_finalization')}
        if chat.call_count != 4:
            raise ValueError('The same four recorded replies were not consumed.')
        rows.append(row)
    # The actual harness completed both candidates before consulting scores.
    for row in rows:
        submission = OUTPUT / row['arm'] / 'submission'
        row['score'] = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=submission,
            candidate_timeout_seconds=360) if (submission / 'results_metadata.jsonl').exists() else None
    unchanged = all(digest(initial / name) == expected for name, expected in config['public_input_hashes'].items())
    report = {'kind': 'actual_entry_frozen_response_replay_not_fresh_accuracy', 'rows': rows,
              'model_calls': 0, 'api_cost_usd': 0, 'public_inputs_unchanged': unchanged,
              'formal_scores_modified': False}
    save(OUTPUT / 'report.json', report)
    print(json.dumps({**report, 'rows': [{key: value for key, value in row.items() if key != 'finalization'} for row in rows]}))


if __name__ == '__main__':
    main()
