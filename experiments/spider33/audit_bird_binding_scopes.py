"""Replay public schema binding diagnostics, not model outputs or official scoring."""

import argparse
from collections import Counter
import importlib.util
import json
import logging
from pathlib import Path
import sys
from unittest.mock import patch
import zipfile

from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent
from audit_bird_crossbench import digest, latest_valid
import prepare_worklist_validation as prep

ROOT = prep.ROOT


def audit():
    archived = ROOT / 'runs/spider33_20261025/worklist_validation_r2/frozen_source/tableflow/extraction/agents/interactive_sql_agent.py'
    name = 'tableflow.extraction.agents._archived_binding_scope_replay'
    spec = importlib.util.spec_from_file_location(name, archived)
    old = importlib.util.module_from_spec(spec)
    sys.modules[name] = old
    spec.loader.exec_module(old)
    archive = ROOT / 'runs/spider33_20261025/bird_crossbench_sources_r1.zip'
    with zipfile.ZipFile(archive) as handle:
        data = handle.read(next(name for name in handle.namelist() if name.endswith('/our.jsonl')))
        manifest = json.loads(handle.read(next(name for name in handle.namelist() if name.endswith('seed20260823.json'))))
    records = latest_valid([json.loads(line) for line in data.splitlines()], manifest['task_ids'])
    changes, counts = [], Counter()
    logging.getLogger('sqlglot').setLevel(logging.ERROR)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline binding replay forbids HTTP')):
        for record in records:
            schema = ''
            for action in record['actions']:
                response = action.get('response') or {}
                if action['action'] == 'get_schema' and isinstance(response, dict):
                    schema = str(response.get('schema') or '')
                if action['action'] != 'submit_sql' or not schema:
                    continue
                arguments = action.get('arguments') or {}
                sql = str(arguments.get('sql') or arguments.get('text') or '')
                before = old.InteractiveSQLAgent._schema_binding_issues(sql, schema)
                after = InteractiveSQLAgent._schema_binding_issues(sql, schema)
                accepted = isinstance(response, dict) and response.get('passed') is True
                counts['observed_submissions_with_prior_public_schema'] += 1
                counts['old_flagged'] += bool(before)
                counts['new_flagged'] += bool(after)
                counts['officially_accepted'] += accepted
                counts['old_flagged_officially_accepted'] += accepted and bool(before)
                counts['new_flagged_officially_accepted'] += accepted and bool(after)
                if before != after:
                    changes.append({'task_id': record['task_id'], 'phase': action['phase'],
                        'sql_sha256': digest(sql.encode()), 'public_schema_sha256': digest(schema.encode()),
                        'officially_accepted': accepted, 'before': before, 'after': after})
    return {'model_calls': 0, 'counts': dict(counts), 'changed_observations': changes,
        'old_source_sha256': digest(archived.read_bytes()), 'archive_sha256': digest(archive.read_bytes()),
        'scope': 'Observed public DDL only; it can become stale after writes. This is a diagnostic guard replay, not rescued tasks or changed BIRD scores.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = audit()
    prep.write(args.output, report)
    print(json.dumps({'model_calls': 0, 'counts': report['counts'], 'changed_observations': len(report['changed_observations'])}))
