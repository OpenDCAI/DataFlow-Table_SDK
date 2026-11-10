"""Inspect runtime-only evidence offline, without using reference answers."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.column_alignment import aligned_column_hypotheses
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import build_datasource_specs, load_case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--tasks-file', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rows = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline inspection')):
        for task in json.loads(args.tasks_file.read_text(encoding='utf-8')):
            family, level = task.rsplit('/', 1)
            case = load_case(args.bench_root / family / 'variants/A', level)
            ctx = CoreToolContext(question=case['question'], datasource_specs=build_datasource_specs(case),
                                  required_columns=case['deliverable_spec'].get('required_columns') or [])
            agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode='format_adaptive', fast_column_alignment=True))
            schema = agent._schema_context(ctx)
            planning = agent._planning_evidence(ctx)
            rows.append({'task': task, 'question': case['question'], 'schema': schema, 'planning': planning,
                         'alignment_all': aligned_column_hypotheses(ctx.profile_samples, ctx.question, limit=100),
                         'profiles': ctx.measured_profiles()})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'model_calls': 0, 'records': rows}, indent=2, default=str), encoding='utf-8')
    print(json.dumps({'tasks': len(rows), 'model_calls': 0, 'output': str(args.output)}))


if __name__ == '__main__':
    main()
