"""Offline accounting regressions for the development runner."""

import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch
from concurrent.futures import Future
import sys

import pytest
import requests


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/run_extraction_baseline.py'
spec = importlib.util.spec_from_file_location('extraction_runtime_audit_runner', SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


@pytest.mark.parametrize('failed', [False, True])
def test_attempt_is_durable_before_dispatch_even_on_transport_failure(tmp_path, failed):
    def transport(*args, **kwargs):
        starts = list((tmp_path / 'attempt-starts').glob('*.jsonl'))
        assert len(starts) == 1
        assert json.loads(starts[0].read_text())['attempt_id']
        if failed:
            raise requests.ReadTimeout('synthetic timeout')
        response = Mock(status_code=200, headers={'x-request-id': 'synthetic'})
        response.json.return_value = {'model': 'test-model', 'usage': {'prompt_tokens': 10},
                                      'choices': [{'finish_reason': 'stop'}]}
        return response

    with patch.dict(os.environ, {'BIRD_API_BASE': 'https://offline.invalid/v1', 'BIRD_API_KEY': 'synthetic-secret'}), \
            patch.object(requests.sessions.Session, 'request', side_effect=transport), \
            patch('tableflow.core.openai_anthropic_proxy.ensure_local_proxy_running'):
        runner.initialize('test-model', str(tmp_path))
        if failed:
            with pytest.raises(requests.ReadTimeout):
                requests.post('https://offline.invalid/v1/chat/completions', json={'model': 'test-model'})
        else:
            requests.post('https://offline.invalid/v1/chat/completions', json={'model': 'test-model'})
    start = json.loads(next((tmp_path / 'attempt-starts').glob('*.jsonl')).read_text())
    end = json.loads(next((tmp_path / 'usage-ledger').glob('*.jsonl')).read_text())
    assert start['attempt_id'] == end['attempt_id']
    assert end['usage_known'] is not failed
    assert 'synthetic-secret' not in json.dumps([start, end])


def test_unfinished_attempt_is_not_misreported_as_zero_cost(tmp_path):
    directory = tmp_path / 'attempt-starts'
    directory.mkdir()
    (directory / 'worker.jsonl').write_text('{"attempt_id":"pending"}\n', encoding='utf-8')
    summary = runner.summarize(tmp_path, [], 1)
    assert summary['unfinished_request_attempts'] == 1
    assert summary['requests'] == 0
    assert summary['estimated_cost_usd'] is None


def test_stop_marker_prevents_an_additional_billable_request(tmp_path):
    (tmp_path / 'stop-requested').write_text('stop', encoding='utf-8')
    with patch.dict(os.environ, {'BIRD_API_BASE': 'https://offline.invalid/v1', 'BIRD_API_KEY': 'offline'}), \
            patch.object(requests.sessions.Session, 'request') as transport, \
            patch('tableflow.core.openai_anthropic_proxy.ensure_local_proxy_running'):
        runner.initialize('test-model', str(tmp_path))
        response = requests.post('https://offline.invalid/v1/chat/completions', json={'model': 'test-model'})
        assert response.status_code == 400
        assert response.json()['error']['type'] == 'evaluation_stopped'
        transport.assert_not_called()
    assert not (tmp_path / 'attempt-starts').exists()
    assert len(list((tmp_path / 'local-cancellations').glob('*.jsonl'))) == 1


def test_request_timeout_and_sql_failure_are_not_confused():
    assert runner.is_request_infrastructure_failure({'exception_type': 'ReadTimeout'})
    assert runner.is_request_infrastructure_failure({'error': 'OpenAI-compatible API error 503: unavailable'})
    assert not runner.is_request_infrastructure_failure({'error': 'SQL execution timeout'})
    assert not runner.is_request_infrastructure_failure({'exception_type': 'ValueError'})
    assert runner.is_request_infrastructure_failure({'exception_type': 'SSLError'})
    assert runner.is_request_infrastructure_failure({'exception_type': 'ProxyError'})
    assert not runner.is_request_infrastructure_failure({'error': 'SQL references a field named ssl_error'})


def test_source_isolation_refuses_a_previously_imported_extractor(tmp_path):
    package = tmp_path / 'tableflow/extraction'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('', encoding='utf-8')
    import tableflow.extraction
    with pytest.raises(RuntimeError, match='refusing to mix'):
        runner.activate_source_root(str(tmp_path))


def test_futility_stop_only_when_target_is_mathematically_unreachable():
    assert runner.target_is_unreachable(27, 45, 60, 45)
    assert not runner.target_is_unreachable(30, 45, 60, 45)
    assert not runner.target_is_unreachable(45, 50, 60, 45)
    assert not runner.target_is_unreachable(0, 60, 60, None)


def test_resume_retains_historical_cost_but_uses_new_session_error_budget(tmp_path):
    variant = tmp_path / 'bench/case/variants/A'
    variant.mkdir(parents=True)
    (variant / 'manifest_public.json').write_text('{}', encoding='utf-8')
    out = tmp_path / 'out'
    out.mkdir()
    old = {'task': 'case/l0', 'case_id': 'case', 'level': 'l0', 'correct': False,
           'execution_success': False, 'elapsed_seconds': 90, 'exception_type': 'ReadTimeout'}
    runner.append_json(out / 'records.jsonl', old)
    start = {'task': 'case/l0', 'attempt_id': 'old'}
    runner.append_json(out / 'attempt-starts/old.jsonl', start)
    runner.append_json(out / 'usage-ledger/old.jsonl', {**start, 'http_status': None, 'usage_known': False})

    class Pool:
        def __init__(self, **kwargs):
            self.submissions = 0
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def submit(self, fn, task):
            self.submissions += 1
            future = Future()
            future.set_result({'task': f'case/{task[1]}', 'case_id': 'case', 'level': task[1],
                               'correct': True, 'execution_success': True, 'elapsed_seconds': 1})
            return future

    pool = Pool()
    args = ['runner', '--bench-root', str(tmp_path / 'bench'), '--output', str(out),
            '--limit', '1', '--levels', 'l0,l1,l2', '--workers', '1', '--max-infra-errors', '1',
            '--retry-infra-task', 'case/l0']
    with patch.dict(os.environ, {'BIRD_API_BASE': 'https://offline.invalid/v1', 'BIRD_API_KEY': 'offline'}), \
            patch.object(sys, 'argv', args), patch.object(runner, 'ProcessPoolExecutor', return_value=pool):
        runner.main()
    summary = json.loads((out / 'summary.json').read_text())
    assert pool.submissions == 3 and summary['completed'] == summary['correct'] == 3
    assert summary['request_errors'] == summary['requests_without_usage'] == 1


def test_runner_uses_restored_public_entry_without_routed_argument(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

    source = tmp_path / 'sales.csv'
    source.write_text('name,amount\nAda,10\nGrace,20\n', encoding='utf-8')
    case = {'case_id': 'synthetic', 'question': 'List sales above 15.',
            'gold_csv': 'unused', 'deliverable_spec': {'required_columns': ['name']}}
    specs = [{'name': 'sales', 'type': 'csv', 'connection_config': {
        'file_path': str(source), 'table_name': 'sales'}}]
    reply = {'content': '{"sql":"SELECT name FROM sales WHERE amount > 15"}',
             'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2, 'cost': 0}}

    def score(rows, *_):
        assert rows == [{'name': 'Grace'}]
        return {'match': True, 'detail': 'synthetic_exact_match'}

    with patch.dict(os.environ, {'EXTRACTION_FAST_API_BASE': 'http://offline.invalid',
                                 'EXTRACTION_FAST_API_KEY': 'offline-only'}), \
            patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch('tableflow_bench.extraction.hdrbench.load_case', return_value=case), \
            patch('tableflow_bench.extraction.hdrbench.build_datasource_specs', return_value=specs), \
            patch('tableflow_bench.extraction.hdrbench.compare_result', side_effect=score), \
            patch.object(OpenAISQLAgent, '_chat', return_value=reply) as chat:
        result = runner.run_task((str(tmp_path / 'synthetic'), 'l0', 'test-model', str(tmp_path / 'out')))
    assert result['execution_success'] and result['correct'], result
    assert chat.call_count == 1


def test_explicit_task_subset_overrides_case_limit_and_levels(tmp_path):
    for name in ('first', 'second'):
        directory = tmp_path / name / 'variants/A'
        directory.mkdir(parents=True)
        (directory / 'manifest_public.json').write_text('{}', encoding='utf-8')
    selected = tmp_path / 'selected.json'
    selected.write_text('["second/l2", "first/l0"]', encoding='utf-8')
    tasks = runner.select_tasks(tmp_path, limit=1, levels=['l1'], model='test',
                                output=tmp_path, tasks_file=selected)
    assert [(Path(task[0]).name, task[1]) for task in tasks] == [('second', 'l2'), ('first', 'l0')]


@pytest.mark.parametrize('keys', [['first/l0', 'first/l0'], ['../elsewhere/l0'], ['first/l9'], {'task': 'first/l0'}])
def test_invalid_task_subset_is_rejected_before_api_calls(tmp_path, keys):
    directory = tmp_path / 'first/variants/A'
    directory.mkdir(parents=True)
    (directory / 'manifest_public.json').write_text('{}', encoding='utf-8')
    selected = tmp_path / 'selected.json'
    selected.write_text(json.dumps(keys), encoding='utf-8')
    with pytest.raises(ValueError):
        runner.select_tasks(tmp_path, limit=1, levels=['l0'], model='test',
                            output=tmp_path, tasks_file=selected)
