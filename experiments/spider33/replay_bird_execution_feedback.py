"""Replay only public BIRD execution-error feedback, without model or reference SQL."""

import argparse
from collections import Counter
import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import patch
import zipfile

from tableflow.extraction.agents import interactive_sql_agent as current
from audit_bird_crossbench import digest, latest_valid

ROOT = Path(__file__).resolve().parents[2]


def replay(archive, archived_source):
    name = 'tableflow.extraction.agents._archived_bird_feedback_replay'
    spec = importlib.util.spec_from_file_location(name, archived_source)
    old = importlib.util.module_from_spec(spec)
    sys.modules[name] = old
    spec.loader.exec_module(old)
    with zipfile.ZipFile(archive) as handle:
        trace = handle.read(next(name for name in handle.namelist() if name.endswith('/our.jsonl')))
        manifest = json.loads(handle.read(next(name for name in handle.namelist() if name.endswith('seed20260823.json'))))
    records = latest_valid([json.loads(line) for line in trace.splitlines()], manifest['task_ids'])
    agents = []
    for module in (old, current):
        instance = object.__new__(module.InteractiveSQLAgent)
        instance.semantic_contract = module.SemanticContractPolicy()
        instance.external_feedback_repair = module.ExternalFeedbackRepairPolicy()
        agents.append(instance)
    rows = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline feedback replay forbids HTTP')):
        for record in records:
            history, schema = [], ''
            for action in record['actions']:
                history.append(action)
                response = action.get('response') or {}
                if action['action'] == 'get_schema' and isinstance(response, dict):
                    schema = str(response.get('schema') or '')
                if action['action'] != 'execute_sql' or not isinstance(response, dict) or response.get('success') is not False:
                    continue
                turn = current.InteractiveExtractionTurn(task_id=record['task_id'], mode='a-interact',
                    phase=action['phase'], objective='', feedback=str(response.get('error') or ''),
                    allowed_actions=(), action_descriptions={}, initial_context={'schema': schema},
                    history=tuple(history))
                before = agents[0]._repair_packet(turn, old._Session(messages=[]))
                after = agents[1]._repair_packet(turn, current._Session(messages=[]))
                rows.append({'task_id': record['task_id'], 'phase': action['phase'],
                    'public_error_sha256': digest(str(response.get('error') or '').encode()),
                    'before_class': before['failure_class'], 'after_class': after['failure_class'],
                    'error_text_preserved': after.get('execution_message') == str(response.get('error') or response.get('message') or '')[:600]})
    return {'model_calls': 0, 'execution_error_events': len(rows),
        'before_classes': dict(Counter(row['before_class'] for row in rows)),
        'after_classes': dict(Counter(row['after_class'] for row in rows)),
        'public_errors_preserved': all(row['error_text_preserved'] for row in rows),
        'archive_sha256': digest(archive.read_bytes()), 'archived_agent_sha256': digest(archived_source.read_bytes()),
        'current_agent_sha256': digest(Path(current.__file__).read_bytes()),
        'scope': 'Feedback routing only. Public objective unavailable in archive, left empty; no task solve, submission, or accuracy gain inferred.',
        'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT / 'runs/spider33_20261025/bird_crossbench_sources_r1.zip')
    parser.add_argument('--archived-source', type=Path, default=ROOT / 'runs/spider33_20261025/worklist_validation_r2/frozen_source/tableflow/extraction/agents/interactive_sql_agent.py')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = replay(args.archive, args.archived_source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
