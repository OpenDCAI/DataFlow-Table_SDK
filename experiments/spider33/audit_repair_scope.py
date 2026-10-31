"""Offline hypothesis audit: proposed derived inputs replaced by their ancestors."""

import argparse
from collections import Counter, defaultdict, deque
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def source_index(workspace):
    index = defaultdict(list)
    for path in sorted(workspace.rglob('*.sql')):
        relative = path.relative_to(workspace)
        if ('models' not in relative.parts or {'target', 'logs', '.git', '_tableflow_source_bindings'}.intersection(relative.parts)
                or not path.resolve().is_relative_to(workspace.resolve()) or path.stat().st_size > 200000):
            continue
        index[path.stem].append({'path': relative.as_posix(), 'sql': path.read_text(encoding='utf-8', errors='replace'),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    return index


def definition_path(index, origin, target, *, maximum_nodes=64):
    from extraction.spider2_dbt.public_inputs import public_input_references
    pending, seen = deque([(origin, [])]), set()
    while pending and len(seen) < maximum_nodes:
        name, path = pending.popleft()
        if name == target:
            return path + [target]
        if name in seen or len(index.get(name, [])) != 1:
            continue
        seen.add(name)
        for dependency in public_input_references(index[name][0]['sql']):
            pending.append((dependency, path + [name]))
    return None


def operators(sql):
    import sqlglot
    from sqlglot import exp
    from extraction.spider2_dbt.public_inputs import compile_public_select
    try:
        query = sqlglot.parse_one(compile_public_select(sql, {}, []), read='duckdb')
    except (ValueError, TypeError, SyntaxError, sqlglot.errors.ParseError):
        return None
    return [name for name in ('Join', 'Where', 'Distinct', 'Group', 'Having', 'Qualify', 'Window', 'Limit', 'Union')
            if query.find(getattr(exp, name))]


def replacements(before, after, index):
    from extraction.spider2_dbt.public_inputs import public_input_references
    old, new = set(public_input_references(before)), set(public_input_references(after))
    results = []
    for removed in sorted(old - new):
        if len(index.get(removed, [])) != 1:
            continue
        source = index[removed][0]
        shape = operators(source['sql'])
        if not shape:
            continue
        for added in sorted(new - old):
            path = definition_path(index, removed, added)
            if path:
                results.append({'removed': removed, 'added': added, 'public_derivation_path': path,
                    'removed_definition_operators': shape,
                    'public_definition_path': source['path'], 'public_definition_sha256': source['sha256']})
    return results


def trial_events(trial, benchmark, group):
    summary = json.loads((trial / 'summary.json').read_text(encoding='utf-8'))
    task = summary['task_id']
    history = trial / 'module-artifacts/project_decisions.jsonl'
    if not history.is_file():
        return {'group': group, 'task_id': task, 'trial': str(trial), 'history_available': False, 'events': []}
    index = source_index(benchmark / 'examples' / task)
    previous, written_sql_names, events, revisions = {}, set(), [], 0
    for number, line in enumerate(history.read_text(encoding='utf-8').splitlines(), 1):
        decision = json.loads(line)['decision']
        if decision['action'] != 'write_file':
            continue
        arguments = decision.get('arguments') or {}
        name = arguments.get('path', '').replace('\\', '/')
        content = arguments.get('content')
        if not name.endswith('.sql') or not isinstance(content, str):
            continue
        if name in previous and previous[name] != content:
            revisions += 1
            found = replacements(previous[name], content, index)
            if found:
                events.append({'model_path': name, 'action_number': number, 'replacements': found,
                    'before_proposal_sha256': hashlib.sha256(previous[name].encode()).hexdigest(),
                    'after_proposal_sha256': hashlib.sha256(content.encode()).hexdigest(),
                    'removed_sources_previously_proposed_for_edit': sorted(
                        {item['removed'] for item in found}.intersection(written_sql_names)),
                    'scope': 'Proposal change and original public graph only; no assumption of actual execution or correctness.'})
        previous[name] = content
        written_sql_names.add(Path(name).stem)
    return {'group': group, 'task_id': task, 'profile': summary['profile'],
        'trial': str(trial.relative_to(ROOT)), 'history_available': True,
        'official_correct_unchanged': summary['score']['correct'], 'sql_revisions': revisions, 'events': events}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    destination = args.output.resolve()
    if not destination.is_relative_to(ROOT) or destination.exists():
        raise SystemExit('Fresh artifact inside the project required.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    combined = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    planned = [('closed_formal_enhanced62', Path(row['trial_directory'])) for row in combined['rows']
               if row['profile'] == 'enhanced']
    planned += [('stopped_candidate_cohort', file.parent) for file in sorted(
        (ROOT / 'runs/spider33_20261022/frozen_cohort_r1/cohort').glob('*/trial/summary.json'))]
    planned += [('new_formal_pair', file.parent) for file in sorted(
        (ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1/pilot').glob('*/trial/summary.json'))]
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        rows = [trial_events(trial, benchmark, group) for group, trial in planned]
        from extraction.spider2_dbt.module_adapter import public_project_context
        task = next(row for row in map(json.loads,
            (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())
            if row['instance_id'] == 'tickit002')
        packet = public_project_context(benchmark / 'examples/tickit002', {},
            objective=task['instruction'], context_mode='input_aware')['relevant_input_definitions']
        packet_hash = hashlib.sha256(json.dumps(packet, sort_keys=True).encode()).hexdigest()
        proof = json.loads((ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1/pilot/'
            'tickit002__enhanced/preflight/preflight.json').read_text(encoding='utf-8'))
        delivery = {'case': 'tickit002', 'reconstructed_input_definition_packet_sha256': packet_hash,
            'matches_actual_formal_preflight': packet_hash == proof['public_context_probe']['input_definition_packet_sha256'],
            'encoded_characters': packet['encoded_characters'],
            'maximum_characters': packet['maximum_characters'],
            'selected_records': [{key: row.get(key) for key in ('name', 'path', 'sql_truncated', 'selection_reason')}
                                 for row in packet['documents']],
            'does_not_prove_model_attention': True, 'raw_upstream_request_payload_was_not_saved': True}
        integrity = json.loads((ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1/'
            'formal_pair_integrity.json').read_text(encoding='utf-8'))
        recorded = next(row for row in integrity['rows'] if row['profile'] == 'enhanced')
        listing_packets = [row for row in recorded['request_packets'] if row['model_path'].endswith('/fct_listings.sql')]
        delivery['actual_listing_module_boundaries'] = {
            'first_aliases': listing_packets[0]['input_aliases'],
            'last_aliases': listing_packets[-1]['input_aliases'],
            'aliases_unchanged': listing_packets[0]['input_aliases'] == listing_packets[-1]['input_aliases'],
            'no_inference_from_another_run': True}
    groups = {}
    for group in sorted({row['group'] for row in rows}):
        selected = [row for row in rows if row['group'] == group]
        groups[group] = {'trials': len(selected), 'histories': sum(row['history_available'] for row in selected),
            'sql_revisions': sum(row.get('sql_revisions', 0) for row in selected),
            'trials_with_pattern': sum(bool(row['events']) for row in selected),
            'pattern_events': sum(len(row['events']) for row in selected),
            'pattern_tasks': sorted({row['task_id'] for row in selected if row['events']})}
    report = {'model_calls': 0, 'model_api_cost_usd': 0, 'gold_metadata_read': False,
        'context_delivery_check': delivery,
        'official_scores_modified': False, 'groups': groups, 'rows': rows,
        'limitations': ['Literal public references only; unsupported variables/macros may hide further cases.',
            'Proposed SQL is not proof of native generated SQL; source graphs may have changed during the historical run.',
            'Groups overlap in tasks and are not pooled as independent observations.',
            'Derived-to-ancestor substitution can be a legitimate correction. No automatic rejection or claimed accuracy gain.']}
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'groups': groups}))


if __name__ == '__main__':
    main()
