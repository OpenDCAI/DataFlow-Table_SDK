"""Translation coverage of cached public input plans; no scoring or model calls."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def audit(output, benchmark):
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    rows = []
    for path in sorted((output / 'cohort').glob('*/trial/summary.json')):
        summary = json.loads(path.read_text(encoding='utf-8'))
        task = summary['task_id']
        calls = summary['record']['metadata'].get('extraction_module_calls') or []
        decisions = path.parent / 'module-artifacts/project_decisions.jsonl'
        if not decisions.is_file():
            continue
        proposals = defaultdict(list)
        prior_cli_override = {}
        config_edits = {}
        override_seen, edited_configs = False, set()
        for line in decisions.read_text(encoding='utf-8').splitlines():
            decision = json.loads(line)['decision']
            if decision['action'] == 'run_dbt' and any(isinstance(value, str) and (
                    value == '--vars' or value.startswith('--vars='))
                    for value in decision.get('arguments', {}).get('options') or []):
                override_seen = True
            if decision['action'] == 'write_file':
                arguments = decision['arguments']
                name = arguments.get('path', '').replace('\\', '/')
                if name.endswith('dbt_project.yml'):
                    edited_configs.add(name)
                if name not in proposals:
                    prior_cli_override[name] = override_seen
                    config_edits[name] = sorted(edited_configs)
                proposals[name].append(arguments.get('content', ''))
        seen = set()
        workspace = benchmark / 'examples' / task
        for call in calls:
            model = call['model_path'].replace('\\', '/')
            if model in seen or not proposals[model]:
                continue
            seen.add(model)
            bindings = {}
            for source in call['source_bridge']:
                if 'schema' in source:
                    bindings[source['alias']] = (source['schema'], source['table'])
                elif 'public_file' in source:
                    extension = Path(source['public_file']).suffix.lower()
                    bindings[source['alias']] = ('file:read_parquet' if extension == '.parquet' else 'file:read_csv_auto',
                                                source['public_file'])
            proposal = proposals[model][0]
            context = logical_dependency_context(workspace, proposal, bindings,
                cli_vars=None if prior_cli_override.get(model) or config_edits.get(model) else {})
            plan = build_public_input_plan(proposal, bindings, context)
            changed = [source['path'] for source in call.get('dependency_context', {}).get('files', [])
                if (not (workspace / source['path']).is_file() or source['sha256'] !=
                    hashlib.sha256((workspace / source['path']).read_bytes()).hexdigest())]
            rows.append({'task_id': task, 'model_path': model, 'status': plan['status'], 'reason': plan['reason'],
                'requested_inputs': plan['requested_inputs'], 'virtual_definitions': len(plan['definitions']),
                'public_definition_changes_since_saved_call': changed,
                'prior_cli_variable_override': prior_cli_override.get(model, False),
                'prior_project_config_edits': config_edits.get(model, []),
                'scope': 'Cached first caller plan; not a prediction of official correctness.'})
    return {'model_calls': 0, 'gold_or_scoring_metadata_read': False,
        'meaning': 'Static public-input translation coverage, not model success or an accuracy gain. '
                   'Uses current original project text; prior config edits disable relation-var resolution. '
                   'Saved physical aliases may include previously generated relations not present initially.',
        'status_counts': dict(Counter(row['status'] for row in rows)),
        'unsupported_reasons': dict(Counter(row['reason'] for row in rows if row['status'] != 'ready')),
        'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=ROOT / 'runs/spider33_20261022/frozen_cohort_r1')
    parser.add_argument('--output', type=Path, help='Fresh coverage artifact; never overwrite a previous audit.')
    args = parser.parse_args()
    report = audit(args.run, ROOT / 'external/spider2-upstream/spider2-dbt')
    destination = args.output or args.run / 'public_input_plan_coverage.json'
    destination = destination.resolve()
    if not destination.is_relative_to(ROOT) or destination.exists():
        raise SystemExit('Use a fresh coverage artifact inside the project.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('model_calls', 'status_counts', 'unsupported_reasons')}))
