"""Compare real HDR schema payloads against the frozen pre-change profiler."""

import ast
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
import zipfile

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools import core_tools
from tableflow_bench.extraction.hdrbench import build_datasource_specs, load_case

import prepare_worklist_validation as prep


def old_profiler(archive, expected_sha256):
    member = 'src/tableflow/extraction/tools/core_tools.py'
    with zipfile.ZipFile(archive) as frozen:
        source = frozen.read(member)
    if hashlib.sha256(source).hexdigest() != expected_sha256:
        raise ValueError('Frozen pre-change source hash mismatch.')
    nodes = [node for node in ast.parse(source).body
             if isinstance(node, ast.FunctionDef) and node.name == '_column_profile']
    if len(nodes) != 1 or 'observed_boolean_domain' in ast.unparse(nodes[0]):
        raise ValueError('One pre-change column profiler required.')
    namespace = dict(vars(core_tools))
    # Evaluate only the isolated historical function, not the archived module.
    exec(compile(ast.Module(body=nodes, type_ignores=[]), member, 'exec'), namespace)
    return namespace['_column_profile']


def schema_signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def run():
    root = prep.ROOT
    output = root / 'runs/spider33_20261026/nullable_boolean_hdr_schema_audit_r1.json'
    if output.exists():
        raise ValueError('Do not overwrite a prior audit.')
    source = root / 'runs/spider33_20261026/airport_ancestor_entry_r2'
    manifest = prep.read(source / 'manifest.json')
    previous = old_profiler(source / 'runtime.zip', manifest['runtime_sha256'][
        'src/tableflow/extraction/tools/core_tools.py'])
    records_file = root / 'runs/extraction_goal52_20261019/relational_grain60/records.jsonl'
    records = [json.loads(line) for line in records_file.read_text(encoding='utf-8').splitlines() if line.strip()]
    if len(records) != 60 or len({row['task'] for row in records}) != 60:
        raise ValueError('The fixed 60-task cohort must be unique and complete.')
    bench = root / 'packages/tableflow-bench/extraction/data/hdrbench_baseline15'
    agent = OpenAISQLAgent(ExtractionConfig())
    rows = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids HTTP')):
        for record in records:
            case = load_case(bench / record['case_id'] / 'variants/A', record['level'])
            specs = build_datasource_specs(case)
            arguments = {'question': case['question'], 'datasource_specs': specs,
                         'required_columns': case['deliverable_spec'].get('required_columns', [])}
            with patch.object(core_tools, '_column_profile', previous):
                before = agent._schema_context(core_tools.CoreToolContext(**arguments))
            after = agent._schema_context(core_tools.CoreToolContext(**arguments))
            evidence = [{'table': table.get('name'), 'column': column['name'],
                         'observation': column['observed_boolean_domain']}
                        for table in after['tables'] for column in table['columns']
                        if 'observed_boolean_domain' in column]
            rows.append({'task': record['task'], 'schema_unchanged': before == after,
                         'old_sha256': schema_signature(before), 'new_sha256': schema_signature(after),
                         'boolean_evidence': evidence})
    report = {'model_calls': 0, 'tasks': len(rows), 'unchanged_schema_payloads': sum(
        row['schema_unchanged'] for row in rows), 'changed_tasks': [row['task'] for row in rows
        if not row['schema_unchanged']], 'input_records_sha256': prep.digest(records_file),
        'old_archive_sha256': prep.digest(source / 'runtime.zip'),
        'current_core_tools_sha256': prep.digest(Path(core_tools.__file__)),
        'scope': 'Schema-only transfer audit; not fresh model accuracy or a full historical runtime comparison.',
        'rows': rows}
    prep.write(output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    run()
