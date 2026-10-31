"""Public dependency coverage/size at captured module boundaries, no model/scorer."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from extraction.spider2_dbt.module_context import logical_dependency_context
from declared_dependency_hints import declared_dependency_hints
from public_model_worklist import worklist
from tableflow.extraction.core.context_retrieval import rank_input_definitions
import prepare_worklist_validation as prep


def verified_capture(job):
    path = (prep.ROOT / job['summary_path']).resolve()
    if (not path.is_relative_to(prep.ROOT / 'runs') or path.name != 'summary.json'
            or prep.digest(path) != job['summary_sha256']):
        raise ValueError('Immutable owned module capture required.')
    summary = prep.read(path)
    if summary['task_id'] != job['task_id']:
        raise ValueError('Capture identity mismatch.')
    # Budget-stop reconciliation may intentionally replace raw score=0 with
    # unscored=None. Context inspection does not validate or reinterpret scores.
    return path, summary


def direct_budget_observation(definitions):
    """Measure an existing retriever, not a newly enabled generation strategy."""
    packet = rank_input_definitions('', definitions,
        seed_names=[row['name'] for row in definitions], maximum_characters=16384,
        maximum_documents=12, maximum_definition_characters=16384)
    documents = packet['documents']
    if any(row['sql'] and row['sql_truncated'] for row in documents):
        raise ValueError('A bounded direct packet must not present SQL previews as full definitions.')
    complete = [row['name'] for row in documents if row['sql'] and not row['sql_truncated']]
    encoded = json.dumps(packet, ensure_ascii=False)
    return {'selected_list_budget': 16384, 'selected_list_characters': packet['encoded_characters'],
        'whole_packet_characters': len(encoded), 'whole_packet_sha256': hashlib.sha256(encoded.encode()).hexdigest(),
        'complete_definition_names': complete,
        'omitted_or_identity_only_names': sorted({row['name'] for row in definitions} - set(complete)),
        'ancestors_not_expanded': True, 'live_generation_modified': False}


def audit(report_path):
    closed = prep.read(report_path)
    if closed['fixed_denominator'] != 62 or len(closed['jobs']) != 62:
        raise ValueError('Fixed62 closed report required.')
    locks = prep.read(prep.ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3/public_input_lock.json')
    rows, counts = [], Counter()
    for job in closed['jobs']:
        if not job.get('summary_path'):
            counts['jobs_without_summary'] += 1
            continue
        summary_path, summary = verified_capture(job)
        project = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples' / job['task_id']
        planned = worklist(project)
        models = {row['suggested_path'].replace('\\', '/'): row for row in planned.get('models', [])}
        for path, sha in planned.get('source_hashes', {}).items():
            if locks[job['task_id']].get(path) != sha:
                raise ValueError('Original public metadata changed.')
        seen = set()
        for call in summary['record'].get('metadata', {}).get('extraction_module_calls', []):
            model_path = str(call.get('model_path') or '').replace('\\', '/')
            if model_path in seen:
                continue
            seen.add(model_path)
            counts['first_model_invocations'] += 1
            model = models.get(model_path)
            if not model or not (call.get('module_request') or {}).get('snapshot_path'):
                counts['no_public_worklist_or_snapshot'] += 1
                continue
            request = call['module_request']
            packet_path = summary_path.parent / 'module-artifacts' / request['snapshot_path']
            if not packet_path.resolve().is_relative_to(summary_path.parent.resolve()) or prep.digest(packet_path) != request['sha256']:
                raise ValueError('Actual module request hash/path changed.')
            packet = prep.read(packet_path)
            hints = declared_dependency_hints(project, model['schema_path'], model['name'])
            if not hints['dependency_refs']:
                counts['no_existing_explicit_dependencies'] += 1
                continue
            for item in hints['candidates']:
                if locks[job['task_id']].get(item['path']) != item['sha256']:
                    raise ValueError('Dependency is not from the original public input lock.')
            old_context = json.loads(packet['semantic_context'])
            supplied = {row['name'] for row in old_context.get('public_logical_model_context', {}).get('definitions', [])}
            aliases = set(packet['input_aliases'])
            seed = ' '.join('{{ ref(' + json.dumps(name) + ') }}' for name in hints['dependency_refs'])
            graph = logical_dependency_context(project, seed, {name: () for name in aliases}, cli_vars={})
            for item in graph.get('definitions', []):
                if locks[job['task_id']].get(item['path']) != item['sha256']:
                    raise ValueError('Transitive definition differs from locked public inputs.')
            direct = [item for item in hints['candidates'] if item['name'] not in aliases]
            direct_budget = direct_budget_observation([{'name': item['name'], 'path': item['path'],
                'source_sha256': item['sha256'], 'sql': (project / item['path']).read_text(encoding='utf-8')}
                for item in direct])
            graph_definitions = graph.get('definitions', [])
            rows.append({'task_id': job['task_id'], 'model_path': model_path,
                'actual_request_sha256': request['sha256'], 'public_schema_sha256': hints['schema_sha256'],
                'declared_refs': hints['dependency_refs'], 'unavailable_direct': hints['unavailable'],
                'already_exposed_physical_refs': sorted(set(hints['dependency_refs']) & aliases),
                'missing_direct_definitions_in_captured_context': sorted({row['name'] for row in direct} - supplied),
                'complete_direct_sql_characters': sum(len((project / row['path']).read_text(encoding='utf-8')) for row in direct),
                'bounded_direct_observation': direct_budget,
                'transitive_definition_count': len(graph_definitions),
                'transitive_packet_characters': len(json.dumps(graph)) if graph else 0,
                'transitive_truncated': bool(graph.get('truncated')),
                'partial_definition_names': [row['name'] for row in graph_definitions if row['truncated']],
                'unavailable_transitive': graph.get('unavailable_references', []),
                'unambiguous_full_direct_definitions_present': all(any(
                    row['name'] == item['name'] and not row['truncated'] and not row['ambiguous_name']
                    for row in graph_definitions) for item in direct)})
    return {'model_calls': 0, 'quota_queries': 0, 'official_scoring_calls': 0,
        'source_report_sha256': prep.digest(report_path), 'counts': dict(counts),
        'eligible_models': len(rows), 'eligible_tasks': len({row['task_id'] for row in rows}),
        'models_with_missing_direct_context': sum(bool(row['missing_direct_definitions_in_captured_context']) for row in rows),
        'models_with_truncated_transitive_context': sum(row['transitive_truncated'] for row in rows),
        'models_with_all_direct_sql_fitting_16k_selected_list': sum(
            not row['bounded_direct_observation']['omitted_or_identity_only_names'] for row in rows),
        'maximum_transitive_packet_characters': max((row['transitive_packet_characters'] for row in rows), default=0),
        'rows': rows, 'scope': 'Actual first saved invocation per model; public locked metadata only. '
            'Observed aliases are invocation-time, not proof of pristine project state. Missing direct context '
            'does not imply the outer agent lacked file access. No reference answers or labels select definitions. '
            'Coverage and size do not prove successful execution, correct semantics or accuracy gain.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline context audit forbids HTTP')):
        result = audit(args.report)
    prep.write(args.output, result)
    print(json.dumps({key: value for key, value in result.items() if key != 'rows'}))
