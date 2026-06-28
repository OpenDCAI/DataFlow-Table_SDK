"""Tests for the stage registry."""

from __future__ import annotations

import pytest

from tableflow.system.registry import StageRegistry, StageSpec, default_registry


async def _dummy(inputs, context):
    return {"success": True, "echo": inputs}


def test_register_and_get():
    r = StageRegistry()
    r.register(StageSpec(name="s1", description="d1", runner=_dummy, produces="x"))
    r.register(StageSpec(name="s2", description="d2", runner=_dummy, produces="y", consumes="x"))
    assert len(r) == 2
    assert r.names() == ["s1", "s2"]
    assert "s1" in r
    assert r.get("s2").consumes == "x"


def test_duplicate_rejected():
    r = StageRegistry()
    r.register(StageSpec(name="s1", description="d1", runner=_dummy))
    with pytest.raises(ValueError):
        r.register(StageSpec(name="s1", description="dup", runner=_dummy))


def test_missing_raises():
    r = StageRegistry()
    with pytest.raises(KeyError):
        r.get("nope")


def test_default_registry_has_three_builtin_stages():
    r = default_registry()
    assert r.names() == ["extraction", "processing", "analysis"]
    assert r.get("processing").consumes == "table_data"
    assert r.get("analysis").consumes == "files"
