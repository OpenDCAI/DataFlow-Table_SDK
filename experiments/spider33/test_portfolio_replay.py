import importlib.util
import json
from pathlib import Path

import pytest


def runner():
    path = Path(__file__).with_name('run_portfolio_selection.py')
    spec = importlib.util.spec_from_file_location('portfolio_replay_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_empty_metadata_is_non_delivery_not_ambiguous(tmp_path):
    path = tmp_path / 'submission/results_metadata.jsonl'
    path.parent.mkdir()
    path.write_text('')
    _, delivered, _ = runner().collect_artifacts(tmp_path)
    assert delivered is False


def test_final_module_sql_replaces_unexecuted_caller_proposal(tmp_path):
    path = tmp_path / 'module-artifacts/project_decisions.jsonl'
    path.parent.mkdir()
    path.write_text(json.dumps({'decision': {'action': 'write_file', 'arguments': {
        'path': 'models/output.sql', 'content': 'select guessed_value'}}}) + '\n')
    final = path.parent / 'sql/models/output.sql'
    final.parent.mkdir(parents=True)
    final.write_text('select actual_value')
    artifacts, _, sources = runner().collect_artifacts(tmp_path)
    assert artifacts['models/output.sql'] == 'select actual_value'
    assert len(sources) == 2


@pytest.mark.parametrize('path', ['../escape.sql', '/outside.sql', 'C:/outside.sql'])
def test_rejects_archived_path_escape(tmp_path, path):
    file = tmp_path / 'module-artifacts/project_decisions.jsonl'
    file.parent.mkdir()
    file.write_text(json.dumps({'decision': {'action': 'write_file', 'arguments': {
        'path': path, 'content': 'select 1'}}}) + '\n')
    with pytest.raises(ValueError):
        runner().collect_artifacts(tmp_path)


def test_score_labels_and_route_names_are_not_judge_inputs(tmp_path, monkeypatch):
    module = runner()
    calls = []
    module.ROOT = tmp_path
    trial = tmp_path / 'trial'
    metadata = trial / 'submission/results_metadata.jsonl'
    metadata.parent.mkdir(parents=True)
    metadata.write_text('')
    task_file = tmp_path / 'external/spider2-upstream/spider2-dbt/examples/spider2-dbt.jsonl'
    task_file.parent.mkdir(parents=True)
    task_file.write_text('\n'.join(json.dumps({'instance_id': f'task{i}', 'instruction': 'Public instruction'}) for i in range(62)))
    rows = [{'task_id': f'task{i}', 'profile': p, 'trial_directory': str(trial),
             'success': i % 2, 'score': 'SECRET_LABEL'} for i in range(62) for p in ('control', 'enhanced')]
    report = tmp_path / 'report.json'
    report.write_text(json.dumps({'rows': rows}))
    module.public_project_context = lambda *a, **kw: {'public_file_inventory': []}
    # Archive creation is tested by the real offline preflight, not this fixture.
    for runtime in ('src/tableflow/extraction/core/portfolio_selection.py',
                    'src/tableflow/extraction/core/judge_reply.py'):
        file = tmp_path / runtime
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('# fixture')
    module.SCRIPTS = tmp_path
    for name in ('run_extraction_baseline.py', 'run_spider2_module_paired.py'):
        (tmp_path / name).write_text('# fixture')
    class Archive:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def write(self, *a): pass
    monkeypatch.setattr(module.zipfile, 'ZipFile', lambda *a, **kw: Archive())
    # __file__ is part of runtime archiving and must stay within fixture root.
    module.__file__ = str(tmp_path / 'runner.py')
    Path(module.__file__).write_text('# runner')
    manifest = module.prepare(tmp_path / 'output', report)
    for job in manifest['jobs']:
        packet = json.loads(Path(job['packet']).read_text(encoding='utf-8'))
        module.select_extraction_candidate(packet['question'], packet['documentation'],
            [module.ExtractionCandidate(**c) for c in packet['candidates']],
            preferred_id=packet['preferred_id'], judge=lambda messages: calls.append(messages))
        assert 'SECRET_LABEL' not in Path(job['packet']).read_text(encoding='utf-8')
    assert not calls  # Both candidates are undelivered in this fixture.
