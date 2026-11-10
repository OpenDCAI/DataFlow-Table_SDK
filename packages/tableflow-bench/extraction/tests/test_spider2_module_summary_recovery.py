import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def restoration(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/restore_spider2_module_summary.py'
    spec = importlib.util.spec_from_file_location('restore_summary', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    trial = tmp_path / 'trial'
    trial.mkdir()
    source = tmp_path / 'source'
    entry = source / 'tableflow/extraction/extraction_entry.py'
    entry.parent.mkdir(parents=True)
    entry.write_text('# fixture\n')
    hashes = {str(entry.relative_to(source)): hashlib.sha256(entry.read_bytes()).hexdigest()}

    def write(relative, value):
        path = trial / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    write('trial_config.json', {'task_id': 'example', 'profile': 'control', 'source_root': str(source),
                                'sources': hashes, 'shared_model_request_limit': 20, 'model': 'test'})
    write('records.jsonl', {'task_id': 'example', 'error_class': None, 'elapsed_seconds': 12,
                           'metadata': {'module_entry_file': str(entry), 'module_source_hashes': hashes,
                                        'extraction_module_calls': [{'success': True}]}})
    write('submission/results_metadata.jsonl', {'instance_id': 'example', 'answer_type': 'file',
                                               'answer_or_path': 'example.duckdb'})
    write('submission/example/example.duckdb', 'fixture candidate bytes')
    write('usage-ledger/events.jsonl', {'attempt_id': 'one', 'requested_model': 'test', 'http_status': 200,
                                      'usage_known': True, 'usage': {'prompt_tokens': 100, 'completion_tokens': 10}})
    write('attempt-starts/events.jsonl', {'attempt_id': 'one'})
    score = write('score.json', {'scorer': 'official_eval_utils.duckdb_match_isolated', 'submitted': 1,
                                 'correct': 0, 'rows': [{'instance_id': 'example', 'score': 0, 'error': None}]})
    return module, trial, score, write


def test_restore_keeps_a_wrong_answer_and_original_record(restoration):
    module, trial, score, _ = restoration
    before = (trial / 'records.jsonl').read_bytes()
    proof = module.restore(trial, score)
    result = json.loads((trial / 'summary.json').read_text())
    assert result['score']['correct'] == 0
    assert result['requests'] == 1
    assert result['usage']['input'] == 100
    assert proof['model_calls'] == 0
    assert before == (trial / 'records.jsonl').read_bytes()
    with pytest.raises(ValueError, match='Never replace'):
        module.restore(trial, score)


@pytest.mark.parametrize('failure', ['score_timeout', 'wrong_task', 'unmatched_attempt', 'source_changed'])
def test_restore_refuses_incomplete_or_untrusted_evidence(restoration, failure):
    module, trial, score, write = restoration
    if failure in {'score_timeout', 'wrong_task'}:
        payload = json.loads(score.read_text())
        payload['rows'][0].update({'error': 'matcher_timeout'} if failure == 'score_timeout'
                                  else {'instance_id': 'other'})
        score.write_text(json.dumps(payload))
    elif failure == 'unmatched_attempt':
        write('attempt-starts/events.jsonl', {'attempt_id': 'uncompleted'})
    else:
        config = json.loads((trial / 'trial_config.json').read_text())
        (Path(config['source_root']) / 'tableflow/extraction/extraction_entry.py').write_text('# changed\n')
    with pytest.raises(ValueError):
        module.restore(trial, score)
    assert not (trial / 'summary.json').exists()
