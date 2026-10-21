"""Rebuild baseline/v1/current prompts offline; no model response is requested."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import types
from unittest.mock import patch
import zipfile

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow_bench.extraction.hdrbench import build_datasource_specs, load_case


ROOT = Path(__file__).resolve().parents[4]


class PromptCaptured(Exception):
    pass


def load_module(name: str, source: str, package: str):
    module = types.ModuleType(name)
    module.__package__ = package
    sys.modules[name] = module
    exec(compile(source, name, 'exec'), module.__dict__)
    return module


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--v1-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    original = subprocess.check_output([
        'git', 'show', '4188f1fa363fa3dfd8a6365337a1c4e8588a227a:src/tableflow/extraction/agents/openai_sql_agent.py'
    ], cwd=ROOT).decode('utf-8-sig')
    baseline = load_module('tableflow.extraction.agents._baseline_prompt', original, 'tableflow.extraction.agents')
    with zipfile.ZipFile(args.v1_source) as archive:
        old_contract = load_module('tableflow.extraction.core._v1_contract',
            archive.read('extraction/core/query_contract.py').decode('utf-8-sig'), 'tableflow.extraction.core')
        v1 = load_module('tableflow.extraction.agents._v1_prompt',
            archive.read('extraction/agents/openai_sql_agent.py').decode('utf-8-sig'), 'tableflow.extraction.agents')
        v1.query_requirements = old_contract.query_requirements
    variants = {'baseline': baseline.OpenAISQLAgent, 'v1': v1.OpenAISQLAgent, 'v2': OpenAISQLAgent}
    records = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit cannot use the network')):
        for directory in sorted(args.bench_root.iterdir()):
            if not directory.is_dir() or directory.name.startswith('_'):
                continue
            for level in ('l0', 'l1', 'l2', 'l3'):
                case = load_case(directory / 'variants/A', level)
                specs = build_datasource_specs(case)
                required = case['deliverable_spec'].get('required_columns') or []
                row = {'task': f'{directory.name}/{level}'}
                for name, agent_type in variants.items():
                    agent = agent_type(ExtractionConfig(model_name='claude-sonnet-5', max_turns=1))
                    ctx = CoreToolContext(question=case['question'], datasource_specs=specs, required_columns=required)
                    def capture(messages):
                        user = messages[1]['content']
                        planning = user.split('Deterministic planning evidence JSON:\n', 1)[1]
                        planning, _ = json.JSONDecoder().raw_decode(planning)
                        row[name] = {
                            'message_chars': sum(len(message['content']) for message in messages),
                            'planning_chars': len(json.dumps(planning, ensure_ascii=False, default=str)),
                            'message_sha256': hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).hexdigest(),
                            'selection': planning.get('selection'),
                        }
                        raise PromptCaptured()
                    with patch.object(agent, '_chat', side_effect=capture):
                        try:
                            agent.run(question=case['question'], runtime=ctx)
                        except PromptCaptured:
                            pass
                records.append(row)
    summary = {name: {
        'mean_message_chars': statistics.mean(row[name]['message_chars'] for row in records),
        'mean_planning_chars': statistics.mean(row[name]['planning_chars'] for row in records),
    } for name in variants}
    summary['v2_policy_reasons'] = dict(Counter(reason for row in records
        for reason in (row['v2']['selection'] or {}).get('reasons', [])))
    report = {'tasks': len(records), 'model_calls': 0,
              'note': 'Reconstructed prompts with the same public schema/evidence tools. Character counts are not provider token counts.',
              'summary': summary, 'records': records}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'records'}, indent=2))


if __name__ == '__main__':
    main()
