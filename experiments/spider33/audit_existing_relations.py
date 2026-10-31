"""Score public starting databases as a zero-model source-reuse diagnostic.

Only tasks whose first captured call already exposes its target relation are
selected, before scoring. This is a benchmark-data audit, NOT agent accuracy.
"""

import argparse
import json
import multiprocessing
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.score import _score_candidate_worker
from run_portfolio_selection import read, write, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output, cohort = args.output.resolve(), args.cohort.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned output required.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = []
    for file in sorted((cohort / 'cohort').glob('*/trial/summary.json')):
        summary = read(file)
        calls = summary['record']['metadata'].get('extraction_module_calls') or []
        if not calls:
            continue
        call = calls[0]
        name = Path(call['model_path'].replace('\\', '/')).stem
        supplied = [row for row in call['source_bridge'] if row.get('table') == name]
        if not supplied:
            continue
        databases = list((benchmark / 'examples' / summary['task_id']).glob('*.duckdb'))
        if len(databases) != 1:
            continue
        tasks.append({'task_id': summary['task_id'], 'captured_existing_target': name,
            'existing_input_aliases': [row['alias'] for row in supplied],
            'database': str(databases[0]), 'database_sha256': digest(databases[0])})
    output.mkdir(parents=True)
    write(output / 'manifest.json', {'selection': 'First module target already exposed before generation; no label selection',
        'model_calls': 0, 'api_cost_usd': 0, 'not_agent_accuracy': True, 'tasks': tasks,
        'runtime_sha256': digest(Path(__file__))})
    context = multiprocessing.get_context('spawn')
    rows = []
    for task in tasks:
        candidate = {'instance_id': task['task_id'], 'answer_or_path': Path(task['database']).name, 'answer_type': 'file'}
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(target=_score_candidate_worker,
            args=(str(benchmark), str(benchmark / 'examples'), candidate, sender))
        process.start()
        sender.close()
        process.join(40)
        if process.is_alive():
            process.terminate()
            process.join(5)
            result = {'score': None, 'error': 'local_40s_watchdog'}
        elif receiver.poll(1):
            result = receiver.recv()
        else:
            result = {'score': None, 'error': 'scorer_process_missing'}
        receiver.close()
        if digest(Path(task['database'])) != task['database_sha256']:
            raise ValueError('Public starting database changed during readonly audit.')
        rows.append({**task, 'official_starting_database_diagnostic': result, 'public_source_unchanged': True})
        write(output / (task['task_id'] + '.json'), rows[-1])
        print(json.dumps({'task': task['task_id'], 'starting_source_score': result}), flush=True)
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'agent_accuracy_verified': False,
        'selected_tasks': len(tasks), 'correct_public_starting_databases': sum(row['official_starting_database_diagnostic'].get('score') == 1 for row in rows),
        'formal_scores_modified': False, 'rows': rows,
        'scope': 'Data availability/caching hypothesis only. Do not substitute these scores for fresh agent runs.'})


if __name__ == '__main__':
    main()
