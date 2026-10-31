"""Verify explicit original-input delivery through the real common DBT runner."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from extraction.spider2_dbt.runner import run_tasks, write_submission_metadata
from extraction.spider2_dbt.score import score_submission_isolated
from prepare_aggregate_repair_diagnostic import offline
from run_portfolio_selection import write, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task-ids', required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    names = args.task_ids.split(',')
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not 1 <= len(names) <= 2:
        raise SystemExit('Fresh owned output and one or two diagnostic tasks required.')
    output.mkdir(parents=True)
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    generator = ModuleDbtGenerator(model='no-model-provided-input', api_base='http://offline.invalid/v1',
        api_key='offline', source_root=ROOT / 'src', provided_completion_mode='all_missing',
        dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    write(output / 'manifest.json', {'task_ids': names, 'model_calls_allowed': 0, 'api_cost_usd': 0,
        'fresh_model_accuracy': False, 'runtime_hashes': {str(path.relative_to(ROOT)): digest(path) for path in [
            Path(__file__), ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/runner.py',
            ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py',
            ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/provided_completion.py']}})
    with offline():
        records = run_tasks(data_path=benchmark / 'examples/spider2-dbt.jsonl', spider2_dbt_root=benchmark,
            task_ids=names, generator=generator, output_path=output / 'records.jsonl',
            run_id='provided-input-integration', submission_dir=output / 'submission', resume=False,
            max_infra_retries=0)
        for record in records:
            if record.error_class is not None or record.metadata.get('pipeline') != 'provided_input_database_reuse_baseline':
                raise ValueError('Provided-input route did not complete through the common runner.')
            if record.input_tokens or record.output_tokens or record.metadata.get('extraction_module_calls'):
                raise ValueError('Do not relabel model-generated work as a zero-model baseline.')
        write_submission_metadata(records, output / 'submission')
        score = score_submission_isolated(spider2_dbt_root=benchmark, submission_dir=output / 'submission',
                                          candidate_timeout_seconds=45)
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'official': score,
        'records': [{'task_id': record.task_id, 'elapsed_seconds': record.elapsed_seconds,
            'pipeline': record.metadata['pipeline'], 'changed_files': record.changed_files,
            'source_database_sha256': record.metadata['provided_database_delivery']['sha256']}
            for record in records], 'scope': 'Provided-input baseline delivery, not model-generated SQL or cohort accuracy.'})
    print(json.dumps({'model_calls': 0, 'official': score}), flush=True)


if __name__ == '__main__':
    main()
