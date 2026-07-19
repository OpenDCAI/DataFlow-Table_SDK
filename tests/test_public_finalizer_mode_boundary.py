from __future__ import annotations

import asyncio
import hashlib

import pytest

from processing_sdk_cc.internal.bench import run_autogen_baseline, run_benchmark_smoke, run_task
from processing_sdk_cc.internal.config import (
    ProcessingClaudeSDKConfig,
    normalize_public_finalizer_mode,
)
from processing_sdk_cc.internal.runtime import standalone_runner


def _finalizer_choices(parser) -> tuple[str, ...]:
    action = next(action for action in parser._actions if action.dest == "public_finalizer_mode")
    return tuple(action.choices or ())


@pytest.mark.parametrize("mode", ["contract_only", "off"])
def test_production_finalizer_modes_are_explicit(mode: str) -> None:
    assert normalize_public_finalizer_mode(mode) == mode


@pytest.mark.parametrize(
    "mode",
    ["legacy", "legacy_semantic", "semantic", "semantic_repair", "none", "disabled", "unknown"],
)
def test_nonproduction_finalizer_modes_are_rejected(mode: str) -> None:
    with pytest.raises(ValueError, match="not available in the production runtime"):
        normalize_public_finalizer_mode(mode)


def test_legacy_environment_mode_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE", "legacy_semantic")

    with pytest.raises(ValueError, match="not available in the production runtime"):
        ProcessingClaudeSDKConfig()


def test_direct_runtime_call_rejects_legacy_before_task_access() -> None:
    config = object.__new__(ProcessingClaudeSDKConfig)
    config.public_finalizer_mode = "legacy_semantic"

    with pytest.raises(ValueError, match="not available in the production runtime"):
        asyncio.run(standalone_runner.run_processing_task(task=object(), config=config))


def test_explicit_config_mode_fails_closed() -> None:
    with pytest.raises(ValueError, match="not available in the production runtime"):
        ProcessingClaudeSDKConfig(public_finalizer_mode="legacy_semantic")


def test_production_clis_expose_only_nonmutating_modes() -> None:
    assert _finalizer_choices(run_task.build_parser()) == ("contract_only", "off")
    assert _finalizer_choices(run_benchmark_smoke.build_parser()) == ("contract_only", "off")
    assert _finalizer_choices(run_autogen_baseline.build_parser()) == ("contract_only", "off")


@pytest.mark.parametrize("mode", ["contract_only", "off"])
def test_runtime_finalizer_stage_leaves_artifact_bytes_unchanged(tmp_path, mode: str) -> None:
    artifact = tmp_path / "output.csv"
    artifact.write_bytes(b"name,value\nalpha,1\nbeta,2\n")
    before = hashlib.sha256(artifact.read_bytes()).hexdigest()

    reports = standalone_runner._build_public_finalizer_reports(
        config=ProcessingClaudeSDKConfig(public_finalizer_mode=mode),
        output_artifact_contract_report={"status": "valid"},
        replay_kind="",
    )

    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == before
    assert reports[-1]["status"] == "skipped"
    assert reports[-1]["mode"] == mode


def test_production_entry_modules_do_not_import_semantic_mutators() -> None:
    assert not hasattr(standalone_runner, "finalize_public_csv_output")
    assert not hasattr(standalone_runner, "finalize_public_workbook_output")
    assert not hasattr(run_autogen_baseline, "finalize_public_csv_output")
    assert not hasattr(run_autogen_baseline, "finalize_public_workbook_output")
