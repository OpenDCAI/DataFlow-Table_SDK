"""Controlled replay of one public-input miss; never pooled into fresh benchmark accuracy."""

import argparse
import asyncio
import copy
import inspect
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import run_upgrade_crossbench as common
from eval_file_io import write_json_atomic as write

ROOT = Path(__file__).resolve().parents[1]
TASK = 'spider__customer_complaints__05794/l3'


def main(variant, experiment=None):
    experiment = experiment.resolve() if experiment else ROOT / 'runs/repair_gap_validation_20261029_r1'
    state = common.read(experiment / 'progress.json')
    if state['state'] not in {'completed', 'prepared'}:
        raise ValueError('Wait until the main queue closes; no extra concurrent model tasks.')
    last = common.read(experiment / 'last_quota.json')['quota']
    initial = common.read(Path(common.read(experiment / 'manifest.json')['shared_initial_quota_path']))
    if initial['total_available'] - last['total_available'] >= 2000000:
        raise ValueError('Less than $1 remains in the observed shared window; skip this optional diagnostic.')
    plan = common.read(experiment / 'manifest.json')
    destination = Path(plan.get('controlled_probe_root') or ROOT / 'runs/repair_gap_iteration_20261029_r1/fixed_sql_probe02')
    output = destination / variant
    output.mkdir(parents=True, exist_ok=False)
    source = experiment / (variant + '_r1') / 'source'
    common.credentials()
    os.environ.update(EXTRACTION_DEV_CAPTURE_REQUESTS='1', EXTRACTION_DEV_CAPTURE_COMPLETIONS='1')
    scripts = ROOT / 'packages/tableflow-bench/extraction/scripts'
    journal = common.load('fixed_sql_gap_journal', scripts / 'run_extraction_baseline.py')
    journal.initialize(common.MODEL, str(output), 'format_adaptive', str(source), stop_on_transport_error=True)
    journal._task_key = TASK + '/' + variant
    budget_module = common.load('fixed_sql_gap_budget', scripts / 'run_spider2_module_trial.py')
    budget = budget_module.install_budget(4, SimpleNamespace(runtime_metadata={}), output)
    from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.tools.core_tools import CoreToolContext
    from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs, compare_result
    if Path(inspect.getfile(HybridSQLAgent)).resolve() != source / 'tableflow/extraction/agents/hybrid_sql_agent.py':
        raise ValueError('Source-isolation gate failed; no model request permitted.')
    case_id, level = TASK.split('/')
    case = load_case(ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15' / case_id / 'variants/A', level)
    old = common.read(ROOT / 'runs/upgrade_crossbench_20261029_r6/jobs/light__spider__customer_complaints__05794__l3__adaptive_evidence/product_result.json')
    specs = build_datasource_specs(case)
    required = case['deliverable_spec']['required_columns']
    core = CoreToolContext(question=case['question'], datasource_specs=specs,
        required_columns=required, semantic_observation_mode='review')
    core.execute_sql(old['last_sql'])
    fixed = {'success': core.last_success is not None, 'last_sql': old['last_sql'], 'error': core.last_error,
        'query_result_data': core.last_success, 'sql_history': core.sql_history,
        'generation_plan': old.get('generation_plan') or {}}
    class FixedFast:
        def run(self, **kwargs):
            return copy.deepcopy(fixed)
    config = ExtractionConfig(model_name=common.MODEL, fast_model_name=common.MODEL, cost_model_name=common.MODEL,
        repair_policy_mode='adaptive_evidence', settings_path=None, repair_max_evidence_calls=2, repair_max_submissions=2,
        fast_context_mode='format_adaptive', fast_column_alignment=True,
        fast_role_bridge=True, fast_singular_grain=True, fast_descriptive_binding=True)
    write(output / 'manifest.json', {'kind': 'retrospective_controlled_sql_repair_not_fresh_benchmark',
        'variant': variant, 'task': TASK, 'max_actual_requests': 4, 'source': str(source),
        'hybrid_agent_file': inspect.getfile(HybridSQLAgent), 'fixed_fast_sql': old['last_sql'],
        'fixed_fast_rows': fixed['query_result_data']['row_count'], 'reference_answers_in_generation': False})
    started = time.monotonic()
    agent = HybridSQLAgent(config, fast_agent=FixedFast(), api_base=os.environ['BIRD_API_BASE'],
                           api_key=os.environ['BIRD_API_KEY'])
    result = asyncio.run(agent.run(question=case['question'], datasource_specs=specs, required_columns=required))
    score = compare_result((result.get('query_result_data') or {}).get('data') or [], case['gold_csv'], case['deliverable_spec'])
    outcome = {'variant': variant, 'correct': bool(result.get('success') and score['match']),
        'score': score, 'actual_requests': budget['used'], 'seconds': time.monotonic() - started,
        'escalated': (result.get('hybrid_metrics') or {}).get('escalated'), 'result': result}
    write(output / 'outcome.json', outcome)
    print({key: outcome[key] for key in ('variant', 'correct', 'actual_requests', 'seconds', 'escalated')})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=['control', 'candidate'], required=True)
    parser.add_argument('--experiment', type=Path)
    args = parser.parse_args()
    main(args.variant, args.experiment)
