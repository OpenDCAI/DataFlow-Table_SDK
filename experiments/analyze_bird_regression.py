"""Offline same-task BIRD diagnostics; observed differences are not causal effects."""

import argparse
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import statistics
import subprocess

import resume_bird_formal as recovery
import run_claude_our_formal as formal


def summarize(old, new):
    if len(old) != 300 or old.keys() != new.keys():
        raise ValueError('Exactly the same unique 300 tasks are required.')
    if any(row.get('error_class') in ('infra_failure', 'cleanup_failure')
           for rows in (old, new) for row in rows.values()):
        raise ValueError('Only fully valid outcomes may enter this comparison.')
    for row in new.values():
        meta = row.get('metadata', {})
        if meta.get('model_step_limit') != 20 or not 0 <= meta.get('actual_model_calls', -1) <= 20:
            raise ValueError('New valid outcome has a mismatched step limit.')
    result = {}
    for phase in ('phase1_passed', 'phase2_passed'):
        lost = [key for key in old if old[key].get(phase) and not new[key].get(phase)]
        gained = [key for key in old if not old[key].get(phase) and new[key].get(phase)]
        evidence, buckets = [], Counter()
        for key in lost:
            row, submits = new[key], []
            for action in row.get('actions', []):
                if action.get('action') == 'submit_sql':
                    submits.append(action)
            used = row['metadata']['actual_model_calls']
            limit = row['metadata']['model_step_limit']
            if limit != 20 or not 0 <= used <= limit:
                raise ValueError('New valid outcome has a mismatched step limit.')
            category = ('model_step_limit_reached' if used == limit else
                        'explicit_agent_error' if row.get('error_class') else
                        'submitted_but_phase_not_passed' if submits else 'no_submission')
            buckets[category] += 1
            evidence.append({'task_id': key, 'new_model_calls': used,
                             'new_error_class': row.get('error_class'),
                             'new_submit_count': len(submits),
                             'new_phase1_passed': bool(row.get('phase1_passed')),
                             'observed_terminal_category': category})
        old_count = sum(bool(row.get(phase)) for row in old.values())
        new_count = sum(bool(row.get(phase)) for row in new.values())
        assert new_count - old_count == len(gained) - len(lost)
        result[phase] = {'old_passed': old_count, 'new_passed': new_count,
            'both_passed': old_count - len(lost), 'lost': len(lost), 'gained': len(gained),
            'lost_terminal_categories': dict(buckets),
            'lost_mean_new_model_calls': statistics.mean(row['new_model_calls'] for row in evidence) if evidence else None,
            'lost_new_phase1_not_passed': sum(not row['new_phase1_passed'] for row in evidence),
            'lost_task_evidence': evidence, 'gained_task_ids': gained}
    return result


def policy_evidence(root):
    relative = 'tableflow/extraction/agents/interactive_sql_agent.py'
    source = root / 'bird_source/sources/current' / relative
    if formal.digest(source) != formal.digest(root / 'stable_profile_r1/source' / relative):
        raise ValueError('Actual BIRD agent differs from the measured product snapshot.')
    job = root / 'bird/runtime/agent_job.py'
    names = ('ExternalFeedbackRepairPolicy', 'SemanticContractPolicy')
    policies = {}
    for node in ast.walk(ast.parse(source.read_text(encoding='utf-8'))):
        if isinstance(node, ast.ClassDef) and node.name in names:
            policies[node.name] = {field.target.id: field.value.value for field in node.body
                if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name)
                and isinstance(field.value, ast.Constant) and type(field.value.value) is bool}
    for node in ast.walk(ast.parse(job.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names:
            policies[node.func.id].update({kw.arg: kw.value.value for kw in node.keywords
                if isinstance(kw.value, ast.Constant) and type(kw.value.value) is bool})
    return {'effective_boolean_policy_from_frozen_source': policies,
            'product_source_sha256': formal.digest(source), 'caller_sha256': formal.digest(job)}


def analyze(root, blob, output):
    if output.exists() or not re.fullmatch('[0-9a-f]{40}', blob):
        raise ValueError('An immutable Git blob and a fresh diagnostic output are required.')
    payload = subprocess.check_output(['git', 'cat-file', 'blob', blob], cwd=formal.ROOT)
    old = {}
    for line in payload.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get('error_class') not in ('infra_failure', 'cleanup_failure'):
            old[row['task_id']] = row
    current = recovery.retained_records(root, set(old))
    new = {key: value['record'] for key, value in current.items()}
    if any(row['metadata'].get('model') != 'claude-sonnet-5'
           for rows in (old, new) for row in rows.values()):
        raise ValueError('Only this same-model comparison is supported.')
    report = {'fixed_tasks': 300, 'model': 'claude-sonnet-5', 'replicate': 2,
        'historical_git_blob': blob, 'historical_stream_sha256': hashlib.sha256(payload).hexdigest(),
        'old_policy_reporting': {key: dict(Counter(str(row['metadata'].get(key)) for row in old.values()))
                                 for key in ('direct_debug_repair', 'grounded_query_spec', 'join_evidence_repair')},
        **policy_evidence(root), 'phases': summarize(old, new),
        'paid_model_calls': 0, 'created_utc': formal.now(),
        'limitations': 'Historical versus current periods, not concurrent paired model draws. '
                      'Old policy fields are reported metadata; new booleans are resolved from frozen '
                      'policy defaults and explicit caller arguments. Their score contribution is '
                      'unproven. Terminal categories are observations, not semantic root causes. '
                      'No SQL, task text, GT, credentials or model prompts are exported.'}
    formal.write(output, report)
    print({key: {name: value for name, value in phase.items()
                 if name not in ('lost_task_evidence', 'gained_task_ids')}
           for key, phase in report['phases'].items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--historical-blob', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    analyze(args.root.resolve(), args.historical_blob, args.output.resolve())
