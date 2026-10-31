"""Measure new observations on immutable saved results; no model or SQL repair."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import Mock, patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from tableflow.extraction.core.result_checks import inspect_null_origins


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Fresh workspace output required.')
    parent = ROOT / 'runs/spider33_20261022/catalog_replay_paid_r1'
    old_file = parent / 'frozen_source/tableflow/extraction/core/result_checks.py'
    spec = importlib.util.spec_from_file_location('frozen_result_checks', old_file)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    manifest = json.loads((parent / 'experiment_manifest.json').read_text(encoding='utf-8'))
    old_name = old_file.relative_to(ROOT).as_posix()
    if sha(old_file) != manifest['runtime_hashes'][old_name]:
        raise ValueError('Original diagnostic code hash changed.')
    report = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'additional_sql_queries': 0, 'gold_or_scoring_metadata_read': False,
        'scope': 'Read-only quality observations, not new answers or an accuracy measurement.',
        'new_official_task_successes': None,
        'source_hashes': {str(path.relative_to(ROOT)): sha(path) for path in (
            ROOT / 'src/tableflow/extraction/core/result_checks.py',
            ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py',
            Path(__file__), old_file)}, 'profiles': []}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        for profile in ('baseline', 'candidate'):
            artifact = parent / profile / 'candidate.parquet'
            before_hash = sha(artifact)
            row = json.loads((parent / profile / 'report.json').read_text(encoding='utf-8'))
            frame = pd.read_parquet(artifact)
            before = frame.copy(deep=True)
            probe = Mock(side_effect=AssertionError('No extra SQL'))
            previous = old.inspect_null_origins(row['sql'], frame, [], execute_probe=probe, cache={})
            observed = inspect_null_origins(row['sql'], frame, [], execute_probe=probe, cache={})
            pd.testing.assert_frame_equal(before, frame)
            assert sha(artifact) == before_hash
            probe.assert_not_called()
            report['profiles'].append({'profile': profile, 'rows': len(frame),
                'artifact_unchanged': True, 'artifact_sha256': before_hash,
                'previous_diagnostics': previous, 'current_diagnostics': observed})
    output.mkdir(parents=True)
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
