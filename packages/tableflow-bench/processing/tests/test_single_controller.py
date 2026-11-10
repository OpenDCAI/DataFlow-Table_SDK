"""Release boundary: one controller, one prompt family, shared workbook capabilities."""
import ast
import dataclasses
from pathlib import Path
import sys

import pytest

import tableflow.processing as processing
from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingRunResult
from tableflow.processing.prompts.workspace import workspace_system_prompt


ROOT = Path(processing.__file__).parent


def test_old_routes_are_removed_not_hidden_behind_a_flag():
    for relative in ('agents/orchestrator.py', 'agents/subagents.py',
                     'prompts/system_prompts.py', 'runtime/standalone_runner.py',
                     'runtime/config.py', 'runtime/agent_selection.py'):
        assert not (ROOT / relative).exists()
    assert {p.name for p in (ROOT / 'prompts').glob('*.py')} == {'__init__.py', 'workspace.py'}
    assert 'tableflow.processing.agents.orchestrator' not in sys.modules
    assert 'tableflow.processing.runtime.standalone_runner' not in sys.modules
    assert 'submit_candidate' not in workspace_system_prompt()


def test_config_contains_no_dead_or_alternate_controller_policy(monkeypatch):
    fields = {f.name for f in dataclasses.fields(ProcessingClaudeSDKConfig)}
    assert not fields & {'processing_controller', 'tool_surface', 'provider_protocol',
        'best_of_n', 'repair_rounds', 'script_replay_enabled', 'candidate_probe_enabled',
        'public_finalizer_mode', 'incremental_execution', 'subagent_max_turns'}
    for protocol in ('openai_chat', 'openai_responses', 'anthropic_messages'):
        assert ProcessingClaudeSDKConfig(swe_provider_protocol=protocol).swe_provider_protocol == protocol
    with pytest.raises(TypeError):
        ProcessingClaudeSDKConfig(tool_surface='legacy')
    monkeypatch.setenv('DF_PROCESSING_CONTROLLER', 'standalone')
    with pytest.raises(ValueError, match='obsolete'):
        ProcessingClaudeSDKConfig()


def test_no_dangling_processing_module_imports():
    modules = {'.'.join(p.relative_to(ROOT.parent.parent).with_suffix('').parts).removesuffix('.__init__')
               for p in ROOT.rglob('*.py')}
    for path in ROOT.rglob('*.py'):
        mod = '.'.join(path.relative_to(ROOT.parent.parent).with_suffix('').parts).removesuffix('.__init__')
        package = mod if path.name == '__init__.py' else mod.rpartition('.')[0]
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = '.'.join(package.split('.')[:len(package.split('.')) - node.level + 1]) if node.level else ''
            base = '.'.join(x for x in (base, node.module or '') if x)
            if base.startswith('tableflow.processing'):
                assert base in modules, (path, node.lineno, base)


def test_result_does_not_publish_empty_legacy_pipeline_records():
    result = ProcessingRunResult('task', 'private/run', False, {}, '').to_dict()
    assert not set(result) & {'attempts', 'selected_attempt', 'memory_snapshot',
        'dual_candidate_selection', 'tabular_ir_path', 'optimizer_plan_path', 'candidate_ledger'}
    assert {'task_outcome', 'latency_breakdown', 'sdk_usage', 'artifact_delivery'} <= set(result)


def test_shared_reading_and_native_contracts_are_still_importable():
    from tableflow.processing.runtime.candidate_probe import CandidateProbeSession
    from tableflow.processing.runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS
    from tableflow.processing.tools.processing_tools import build_processing_mcp_server
    from tableflow.processing.runtime.excel_recalculation import recalculate_workbook_copies
    assert CandidateProbeSession and build_processing_mcp_server and recalculate_workbook_copies
    assert {'pivot', 'chart', 'read', 'write'} <= set(WORKBOOK_PARAMETER_CONTRACTS)
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    assert callable(WorkspaceOwner._calculate)
