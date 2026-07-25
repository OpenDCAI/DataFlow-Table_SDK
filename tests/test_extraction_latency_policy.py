from types import SimpleNamespace

from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
from tableflow.extraction.config import ExtractionConfig


def _context(tables):
    return SimpleNamespace(schema_context={"tables": tables})


def _table(name, columns, **extra):
    return {
        "name": name,
        "columns": [{"name": column, "dtype": "object"} for column in columns],
        **extra,
    }


def test_adaptive_policy_uses_fast_path_for_small_clean_schema():
    agent = ClaudeSQLAgent(ExtractionConfig(tool_policy="latency_adaptive"))
    ctx = _context([_table("scores", ["name", "score"])])

    assert agent._resolve_tool_policy(ctx) == "latency_fast"


def test_adaptive_policy_falls_back_for_dirty_schema():
    agent = ClaudeSQLAgent(ExtractionConfig(tool_policy="latency_adaptive"))
    ctx = _context([_table("scores", ["k0", "k1", "field_2", "name"])])

    assert agent._resolve_tool_policy(ctx) == "baseline"


def test_adaptive_policy_falls_back_for_many_datasources_or_schema_error():
    agent = ClaudeSQLAgent(ExtractionConfig(tool_policy="latency_adaptive"))
    many_tables = [_table(f"table_{index}", ["id"]) for index in range(4)]
    error_context = _context([{"name": "broken", "error": "cannot load"}])

    assert agent._resolve_tool_policy(_context(many_tables)) == "baseline"
    assert agent._resolve_tool_policy(error_context) == "baseline"


def test_adaptive_policy_does_not_route_on_benchmark_level_labels():
    agent = ClaudeSQLAgent(ExtractionConfig(tool_policy="latency_adaptive"))
    ctx = _context([_table("scores", ["name", "score"])])

    assert agent._resolve_tool_policy(ctx, level="l0") == "latency_fast"
    assert agent._resolve_tool_policy(ctx, level="l2") == "latency_fast"
    assert agent._resolve_tool_policy(ctx, level="l3") == "latency_fast"


def test_default_policy_remains_baseline_until_ablation_passes():
    assert ExtractionConfig().tool_policy == "baseline"
