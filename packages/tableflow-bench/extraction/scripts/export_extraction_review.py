"""Export allowlisted, data-free evidence from an existing development run."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from compare_extraction_routes import describe


METRICS = (
    'planned', 'completed', 'correct', 'execution_success', 'accuracy',
    'complete', 'mean_seconds', 'mean_all_attempt_seconds', 'p50_seconds',
    'p90_seconds', 'journal_span_seconds', 'requests', 'request_errors',
    'requests_without_usage', 'unfinished_attempts', 'input_tokens',
    'output_tokens', 'cached_input_tokens', 'uncached_input_tokens',
    'estimated_cost_usd', 'requested_models', 'reported_models', 'by_level',
)
CONFIG = (
    'model', 'entry_point', 'pipeline', 'repair_mode', 'product_max_turns',
    'workers', 'context_mode', 'semantic_review', 'semantic_planning',
    'evidence_checks', 'column_alignment', 'population_review', 'role_bridge',
    'precision_review', 'singular_grain', 'descriptive_binding',
    'request_timeout_seconds', 'fast_max_output_tokens',
)


def export(control: Path, enhanced: Path, source: Path) -> dict:
    config = json.loads((enhanced / 'run_config.json').read_text(encoding='utf-8'))
    hashes, lf_hashes = {}, {}
    for relative, expected in config['sources'].items():
        relative_path = Path(relative.replace('\\', '/'))
        if relative_path.parts[0] == 'src':
            relative_path = Path(*relative_path.parts[1:])
        path = source / relative_path
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f'Product differs from evaluated snapshot: {relative}')
        hashes[relative.replace('\\', '/')] = actual
        lf_hashes[relative.replace('\\', '/')] = hashlib.sha256(
            path.read_bytes().replace(b'\r\n', b'\n')
        ).hexdigest()

    versions, outcomes = {}, {}
    for label, run in [('control', control), ('enhanced', enhanced)]:
        metrics, records = describe(run)
        if not metrics['complete'] or metrics['unfinished_attempts']:
            raise ValueError(f'Incomplete evidence: {label}')
        versions[label] = {key: metrics[key] for key in METRICS}
        outcomes[label] = records
    if outcomes['control'].keys() != outcomes['enhanced'].keys():
        raise ValueError('Task cohorts differ')
    tasks = []
    for task in sorted(outcomes['enhanced']):
        row = {'task': task}
        for label in versions:
            record = outcomes[label][task]
            row[label] = {key: record.get(key) for key in (
                'correct', 'execution_success', 'elapsed_seconds',
            )}
        tasks.append(row)

    audit = json.loads((enhanced / 'error_audit.json').read_text(encoding='utf-8'))
    local = json.loads((enhanced / 'local_guard_audit.json').read_text(encoding='utf-8'))
    return {
        'scope': 'One sequential comparison on a repeatedly used development cohort; not held-out generalization.',
        'excluded': ['credentials', 'datasets', 'prompts', 'SQL', 'result rows', 'reference answers', 'raw HTTP logs'],
        'configuration': {key: config.get(key) for key in CONFIG},
        'source_sha256': hashes,
        'source_sha256_lf': lf_hashes,
        'hash_note': 'Raw hashes identify evaluated Windows bytes; LF-normalized hashes support Git checkout verification.',
        'versions': versions,
        'paired_gains': sum(not row['control']['correct'] and row['enhanced']['correct'] for row in tasks),
        'paired_losses': sum(row['control']['correct'] and not row['enhanced']['correct'] for row in tasks),
        'offline_audit': {key: audit[key] for key in (
            'tasks', 'recorded_correct', 'stored_score_reproduced',
            'all_sql_results_reproduced', 'all_replayed_scores_reproduced',
        )},
        'local_edit_audit': {key: local[key] for key in (
            'model_calls', 'tasks_with_local_edits', 'rescued', 'regressed', 'scope',
        )},
        'tasks': tasks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control', type=Path, required=True)
    parser.add_argument('--enhanced', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True,
                        help='Source root containing tableflow/extraction.')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    evidence = export(args.control, args.enhanced, args.source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(evidence, indent=2, ensure_ascii=True) + '\n', encoding='utf-8')
    print(f'Exported {len(evidence["tasks"])} paired task outcomes; no model calls.')


if __name__ == '__main__':
    main()
