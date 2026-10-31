"""Public-source, scripted-SQL Entry replay; no generation, repair or scoring calls."""

import argparse
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from extraction.spider2_dbt.module_adapter import export_sources
from extraction.spider2_dbt.module_context import load_public_yaml
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.extraction_entry import ExtractionEntry
from public_output_test_contract import derive_output_contract
import prepare_worklist_validation as prep
from audit_public_output_constraints import verified_summary


def replay():
    closed = prep.read(prep.ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json')
    job = next(row for row in closed['jobs'] if row['task_id'] == 'synthea001')
    summary_path = verified_summary(job)
    summary = prep.read(summary_path)
    call = summary['record']['metadata']['extraction_module_calls'][0]
    trial = summary_path.parent
    request_path = trial / 'module-artifacts' / call['module_request']['snapshot_path']
    if prep.digest(request_path) != call['module_request']['sha256']:
        raise ValueError('Captured module request changed.')
    packet = prep.read(request_path)
    project = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples/synthea001'
    database = project / 'synthea.duckdb'
    initial_hash = prep.digest(database)
    if prep.read(trial / 'trial_config.json')['public_input_hashes']['synthea.duckdb'] != initial_hash:
        raise ValueError('Original public database hash changed.')
    schema = project / 'models/omop/_omop__models.yml'
    declaration = next(row for row in load_public_yaml(schema)['models'] if row['name'] == 'cost')
    proposed = derive_output_contract(declaration)
    rows = []
    with tempfile.TemporaryDirectory(prefix='synthea-contract-handoff-') as directory:
        specs, _, bridge = export_sources(project, Path(directory))
        if bridge != call['source_bridge']:
            raise ValueError('Original source aliases/schema/counts differ from captured first invocation.')
        for arm in ('off', 'on'):
            entry = ExtractionEntry(model_name='offline', fast_model_name='offline',
                fast_api_base='http://offline.invalid/v1', fast_api_key='offline', max_turns=1,
                pipeline_mode='hybrid', fast_context_mode='off')
            options = {'output_contract': proposed['output_contract']} if arm == 'on' else {}
            with patch.object(OpenAISQLAgent, '_chat', return_value={
                    'content': json.dumps({'sql': call['last_sql']}), 'usage': {}}) as scripted:
                result = entry.extract(question=packet['question'], datasource_specs=specs,
                    required_columns=packet['required_columns'],
                    semantic_context=packet.get('semantic_context', ''), **options)
            evidence = result.get('output_contract_repair_evidence') or {}
            rows.append({'arm': arm, 'scripted_generation_calls': scripted.call_count,
                'success': result.get('success'), 'rows': (result.get('query_result_data') or {}).get('row_count'),
                'validation': result.get('output_contract_validation'),
                'candidate_sql_preserved': evidence.get('candidate_sql') == call['last_sql'],
                'rejected_candidate_feedback_available': bool(evidence)})
    if prep.digest(database) != initial_hash:
        raise ValueError('Offline replay changed the original public database.')
    return {'task_id': 'synthea001', 'model_calls': 0, 'official_scoring_calls': 0,
        'summary_sha256': prep.digest(summary_path), 'actual_request_sha256': prep.digest(request_path),
        'original_database_sha256': initial_hash, 'public_schema_sha256': prep.digest(schema),
        'source_bridge_matches_recorded_first_invocation': True, 'sql_and_source_data_modified': False,
        'rows': rows, 'scope': 'Same captured first SQL through actual Entry on original public inputs. '
            'Scripted model responses; proves rejection/feedback control flow, not real model repair or task correctness.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        report = replay()
    prep.write(args.output, report)
    print(json.dumps(report))
