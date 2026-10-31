"""Grade saved pre-repair SQL offline; entering repair is not itself a recovered answer."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from eval_file_io import write_json_atomic as write
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs, compare_result

ROOT = Path(__file__).resolve().parents[1]


def main(output=None):
    output = output.resolve() if output else ROOT / 'runs/repair_gap_validation_20261029_r1'
    finished = json.loads((output / 'finished.json').read_text(encoding='utf-8'))
    tasks = {name: {row['task'] for row in finished if row['kind'] == 'light'
                   and row['valid'] and row['variant'] == name} for name in ('control', 'candidate')}
    common = tasks['control'] & tasks['candidate']
    rows = []
    for outcome in finished:
        if (outcome['kind'] != 'light' or not outcome['valid'] or outcome['task'] not in common
                or not outcome.get('escalated')):
            continue
        result_root = Path(outcome.get('result_root') or output / (outcome['variant'] + '_r1'))
        product = json.loads((result_root / 'jobs' / outcome['id'] / 'product_result.json').read_text(encoding='utf-8'))
        identity, level = outcome['task'].split('/')
        case = load_case(ROOT / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15' / identity / 'variants/A', level)
        core = CoreToolContext(question=case['question'], datasource_specs=build_datasource_specs(case),
                              required_columns=case['deliverable_spec'].get('required_columns') or [])
        sql = product['hybrid_metrics']['fast_sql']
        with patch('requests.sessions.Session.request', side_effect=AssertionError('No network in SQL replay')):
            core.execute_sql(sql)
        score = compare_result((core.last_success or {}).get('data') or [], case['gold_csv'], case['deliverable_spec'])
        before = bool(core.last_success is not None and score['match'])
        rows.append({'variant': outcome['variant'], 'task': outcome['task'], 'before_correct': before,
            'final_correct': outcome['correct'], 'recovered': not before and outcome['correct'],
            'regressed': before and not outcome['correct'], 'fast_sql': sql,
            'repair_trigger': product['hybrid_metrics']['escalation_reasons'], 'actual_model_calls': 0})
    summary = {variant: {'entered_repair': sum(row['variant'] == variant for row in rows),
        'recovered': [row['task'] for row in rows if row['variant'] == variant and row['recovered']],
        'regressed': [row['task'] for row in rows if row['variant'] == variant and row['regressed']]}
        for variant in ('control', 'candidate')}
    write(output / 'repair_recovery_replay.json', {'actual_model_calls': 0, 'common_valid_tasks': sorted(common),
        'summary': summary, 'rows': rows})
    print(json.dumps(summary))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    main(parser.parse_args().output)
