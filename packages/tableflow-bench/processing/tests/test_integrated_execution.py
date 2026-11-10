"""Execution invariants at the Processing-owned loop boundary; no provider calls."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tableflow.processing.agents.execution_loop import ExecutionConfig, TaskStatement, WorkspaceAgent


def _call(identity, name, arguments):
    return {'id': identity, 'type': 'function', 'function': {'name': name, 'arguments': arguments}}


def _agent(tmp_path, outputs, *, max_requeries=3):
    executed, requests = [], []
    owner = SimpleNamespace(private=tmp_path, submission=None, model_view=lambda value: value)

    def dispatch(name, arguments):
        executed.append((name, copy.deepcopy(arguments)))
        if name == 'submit':
            owner.submission = {'paths': ['output/result.csv'], 'explicit': True}
        return {'value': arguments}

    owner.dispatch = dispatch
    config = ExecutionConfig.model_validate({
        'model': {'name': 'openai/offline', 'max_input_tokens': 10000, 'max_output_tokens': 100,
                  'retry': {'retries': 1}, 'per_instance_cost_limit': 0},
        'templates': {'system_template': 'Use workspace files.', 'instance_template': '{{problem_statement}}',
                      'next_step_template': '{{observation}}', 'next_step_no_output_template': 'Empty.',
                      'max_observation_length': 10},
        'tools': {'commands': [
            {'name': 'echo', 'docstring': 'Echo text.', 'arguments': [
                {'name': 'text', 'type': 'string', 'description': 'Text.', 'required': True}]},
            {'name': 'submit', 'docstring': 'Submit.', 'arguments': []}],
            'execution_timeout': 10, 'total_execution_timeout': 30},
        'max_requeries': max_requeries,
    })
    agent = WorkspaceAgent(owner, config)
    responses = iter(outputs)

    def query(history):
        requests.append(agent.model._history_to_messages(history))
        agent.model.stats.api_calls += 1
        return copy.deepcopy(next(responses))

    agent.model.query = query
    return agent, executed, requests


def test_batch_history_retains_reasoning_and_order_without_reclipping(tmp_path):
    reasoning = {'thinking_blocks': [{'type': 'thinking', 'thinking': 'inspect', 'signature': 'signed'}],
        'reasoning_content': 'reasoning', 'reasoning_items': [{'type': 'reasoning', 'encrypted_content': 'opaque'}],
        'reasoning_details': [{'type': 'reasoning.encrypted', 'data': 'retained'}]}
    calls = [_call('a', 'echo', {'text': '0 False ' + 'x' * 200}), _call('b', 'echo', '{"text":"second"}')]
    outputs = [{'message': '', 'tool_calls': calls, **reasoning},
               {'message': '', 'tool_calls': [_call('c', 'submit', '{}')]}]
    agent, executed, requests = _agent(tmp_path, outputs)
    agent.run(TaskStatement(id='task', text='Edit.', extra_fields={}), tmp_path)
    assert [name for name, _ in executed] == ['echo', 'echo', 'submit']
    assert len(requests) == 2 and agent.info['exit_status'] == 'submitted'
    assistant, first, second = requests[1][-3:]
    for name, value in reasoning.items():
        assert assistant[name] == value
    assert first['tool_call_id'] == 'a' and second['tool_call_id'] == 'b'
    assert json.loads(first['content'])['value']['text'] == '0 False ' + 'x' * 200
    assert assistant['tool_calls'][0]['function']['arguments'] == json.dumps(calls[0]['function']['arguments'])
    assert agent.trajectory[0]['query'] == agent.history[:2]
    assert outputs[0]['tool_calls'][0]['function']['arguments'] == calls[0]['function']['arguments']


def test_invalid_batch_has_no_partial_execution_and_retains_rejected_proposal(tmp_path):
    calls = [_call('a', 'echo', '{"text":"first"}'), _call('b', 'unknown', '{}')]
    agent, executed, requests = _agent(tmp_path, [
        {'message': '', 'tool_calls': calls},
        {'message': '', 'tool_calls': [_call('c', 'submit', '{}')]},
    ])
    agent.run(TaskStatement(id='task', text='Edit.', extra_fields={}), tmp_path)
    assert executed == [('submit', {})]
    assert 'Rejected tool calls (not executed)' in requests[1][-2]['content']
    assert 'unknown' in requests[1][-2]['content']
    assert len(agent.trajectory) == 2  # rejected proposal and the submitted step


@pytest.mark.parametrize('text', [
    '###SWE-AGENT-RETRY-WITH-OUTPUT###', '###SWE-AGENT-RETRY-WITHOUT-OUTPUT###',
    '###SWE-AGENT-EXIT-FORFEIT###', '<<SWE_AGENT_SUBMISSION>>',
])
def test_output_text_cannot_control_execution_or_submission(tmp_path, text):
    agent, executed, requests = _agent(tmp_path, [
        {'message': '', 'tool_calls': [_call('a', 'echo', json.dumps({'text': text}))]},
        {'message': '', 'tool_calls': [_call('b', 'submit', '{}')]},
    ])
    agent.run(TaskStatement(id='task', text='Edit.', extra_fields={}), tmp_path)
    assert len(requests) == 2 and [name for name, _ in executed] == ['echo', 'submit']
    assert json.loads(requests[1][-1]['content'])['value']['text'] == text


def test_default_sdk_runs_when_standalone_framework_imports_are_blocked(tmp_path):
    script = r'''
import importlib.abc, os, sys
from pathlib import Path
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'sweagent', 'swerex'} or '._vendor.sweagent' in fullname:
            raise AssertionError(fullname)
sys.meta_path.insert(0, Guard())
before = {key: value for key, value in os.environ.items() if key.startswith('SWE_AGENT_')}
from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingClaudeSDKEntry, ProcessingTask
root = Path(sys.argv[1])
cfg = ProcessingClaudeSDKConfig(output_root=root/'private', swe_native_excel=False, swe_offline_actions=[
    {'tool':'run_python', 'arguments':{'code':'from pathlib import Path; Path("output/result.csv").write_text("x\\n2\\n")'}},
    {'tool':'submit', 'arguments':{'paths':['output/result.csv']}}])
result = ProcessingClaudeSDKEntry(cfg).run_task(ProcessingTask('Set x to 2.', [], root/'public'))
assert result.success and result.sdk_usage['credits'] == 0
assert {key:value for key,value in os.environ.items() if key.startswith('SWE_AGENT_')} == before
assert Path(result.selected_artifacts[0]).read_text() == 'x\n2\n'
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)], capture_output=True,
        encoding='utf8', errors='replace', timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    assert result.returncode == 0, result.stderr
