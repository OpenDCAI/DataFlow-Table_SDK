"""Offline coverage of public DBT documentation referenced by failed models."""

from collections import Counter
import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def main():
    from extraction.spider2_dbt.module_adapter import model_contract, semantic_documentation
    report = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    rows, totals = [], Counter()
    for row in report['rows']:
        if row['profile'] != 'enhanced':
            continue
        workspace = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / row['task_id']
        summary = json.loads((Path(row['trial_directory']) / 'summary.json').read_text(encoding='utf-8'))
        descriptions = []
        for call in summary['record']['metadata'].get('extraction_module_calls') or []:
            contract = model_contract(workspace, workspace / call['model_path'].replace('\\', '/'))
            descriptions.append(semantic_documentation(contract))
        references = set(re.findall(r'''\bdoc\(\s*['"]([^'"]+)['"]\s*\)''', '\n'.join(descriptions)))
        definitions = {}
        if references:
            for file in workspace.rglob('*.md'):
                if not file.resolve().is_relative_to(workspace.resolve()) or file.stat().st_size > 1000000:
                    continue
                text = file.read_text(encoding='utf-8', errors='replace')
                for name, content in re.findall(r'\{%[-+]?\s*docs\s+([A-Za-z_][A-Za-z0-9_]*)\s*[-+]?%\}(.*?)\{%[-+]?\s*enddocs\s*[-+]?%\}', text, re.S):
                    if name in references:
                        definitions.setdefault(name, []).append({'path': file.relative_to(workspace).as_posix(),
                                                                 'characters': len(content.strip())})
        item = {'task_id': row['task_id'], 'previous_correct': bool(row['success']),
                'referenced_names': sorted(references), 'resolvable_public_definitions': definitions,
                'missing_names': sorted(references - set(definitions)),
                'scope': 'Public metadata coverage only; no gold or model calls.'}
        rows.append(item)
        if definitions:
            totals['correct_with_resolvable_doc_refs' if row['success'] else 'incorrect_with_resolvable_doc_refs'] += 1
        totals['tasks'] += 1
    path = ROOT / 'runs/spider33_20261022/public_doc_coverage.json'
    path.write_text(json.dumps({'model_calls': 0, 'totals': totals, 'rows': rows}, indent=2), encoding='utf-8')
    print(json.dumps(totals))


if __name__ == '__main__':
    main()
