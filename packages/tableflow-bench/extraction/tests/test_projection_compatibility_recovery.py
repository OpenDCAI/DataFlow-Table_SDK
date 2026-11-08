"""Offline compatibility evidence is not converted into benchmark correctness."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import audit_projection_compatibility_recovery as replay


def test_unknown_interface_and_parser_crash_remain_distinct():
    unknown = replay.interface(SimpleNamespace(declared_projection_columns=lambda sql: []), 'unknown')
    def broken(sql):
        raise AttributeError('missing scope API')
    failed = replay.interface(SimpleNamespace(declared_projection_columns=broken), 'public query')
    assert unknown == {'columns': [], 'error': None}
    assert failed['columns'] is None and failed['error'] == 'AttributeError'
    assert 'score' not in unknown and 'score' not in failed


def test_public_sql_scope_never_opens_gold_or_data_files(tmp_path):
    models = tmp_path / 'examples/task/models'
    models.mkdir(parents=True)
    (models / 'result.sql').write_text('SELECT id FROM public_input', encoding='utf-8')
    (models / 'data.csv').write_text('not SQL', encoding='utf-8')
    (tmp_path / 'gold.sql').write_text('PRIVATE_GOLD_SHOULD_NOT_BE_READ')
    rows = list(replay.public_sql(tmp_path, ('task',)))
    assert rows == [('task', 'examples/task/models/result.sql', 'SELECT id FROM public_input')]


def test_missing_trace_does_not_become_an_inferred_failure(tmp_path):
    assert replay.failure_inventory(tmp_path) == []


def test_recovery_does_not_replace_an_existing_evidence_directory(tmp_path):
    with pytest.raises(ValueError, match='Fresh compatibility evidence'):
        replay.stage(tmp_path, tmp_path)
