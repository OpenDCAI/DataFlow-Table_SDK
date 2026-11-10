"""Reproduction assets are pinned, relocatable, and never include task data."""
from pathlib import Path
import hashlib
from io import BytesIO
from unittest.mock import patch

import pytest

from tableflow_bench.processing import official_assets as assets
from tableflow_bench.processing import cli, sheetcopilot_cli, citbench_cli, citbench_pilot_cli


def test_lock_is_code_only_and_revision_pinned():
    lock = assets.load_lock()
    assert set(lock["sources"]) == {"spreadsheetbench2", "sheetcopilot"}
    for source in lock["sources"].values():
        assert len(source["revision"]) == 40
        assert source["files"]
        for path, digest in source["files"].items():
            assert not path.endswith((".xlsx", ".csv", ".jsonl"))
            assert not path.startswith(("data/", "dataset/"))
            assert len(digest) == 64


def test_download_checks_hash_and_does_not_replace_local_changes(tmp_path):
    payload = b"# upstream source\n"
    sources = {"example": {"repository": "https://github.com/owner/repo", "revision": "a" * 40,
                           "files": {"evaluation.py": hashlib.sha256(payload).hexdigest()}}}
    with patch.object(assets, "urlopen", return_value=BytesIO(payload)) as request:
        assets.acquire(tmp_path, sources)
        assert request.call_count == 1
    assert assets.verify(tmp_path, sources) == []
    with patch.object(assets, "urlopen", side_effect=AssertionError("no repeat download")):
        assets.acquire(tmp_path, sources)
    (tmp_path / "example/evaluation.py").write_bytes(b"local edit")
    with pytest.raises(ValueError, match="Refusing to replace"):
        assets.acquire(tmp_path, sources)
    assert assets.verify(tmp_path, sources)


def test_bad_download_never_becomes_an_evaluator(tmp_path):
    sources = {"example": {"repository": "https://github.com/owner/repo", "revision": "a" * 40,
                           "files": {"evaluation.py": "0" * 64}}}
    with patch.object(assets, "urlopen", return_value=BytesIO(b"different")):
        with pytest.raises(ValueError, match="hash mismatch"):
            assets.acquire(tmp_path, sources)
    assert not (tmp_path / "example/evaluation.py").exists()


@pytest.mark.parametrize("path", ["../outside.py", "/outside.py", "folder\\outside.py"])
def test_asset_paths_stay_in_the_selected_directory(tmp_path, path):
    with pytest.raises(ValueError):
        assets._target(tmp_path, "example", path)


def test_installed_cli_defaults_follow_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ["TABLEFLOW_BENCH_PROJECT_ROOT", "TABLEFLOW_BENCH_SB2_DATA_ROOT", "TABLEFLOW_BENCH_SHEETCOPILOT_ROOT",
                "TABLEFLOW_BENCH_CITBENCH_ROOT", "TABLEFLOW_BENCH_CITBENCH_DATA_ROOT"]:
        monkeypatch.delenv(key, raising=False)
    assert cli.default_data_root() == tmp_path / "packages/tableflow-bench/processing/data/third_party/spreadsheetbench2/data"
    assert cli.default_official_repo() == tmp_path / "packages/tableflow-bench/processing/data/third_party/spreadsheetbench2"
    assert sheetcopilot_cli.default_data_root() == tmp_path / "packages/tableflow-bench/processing/data/third_party/sheetcopilot"
    assert cli.default_output_root().is_relative_to(tmp_path)
    assert citbench_cli.default_data_root() == tmp_path / "packages/tableflow-bench/processing/data/third_party/citbench"
    assert citbench_pilot_cli.default_source_root() == tmp_path / "packages/tableflow-bench/processing/data/third_party/citbench"
    assert citbench_pilot_cli.default_dataset_root() == tmp_path / "runs/citbench/dataset"
    assert citbench_pilot_cli.default_output_root().is_relative_to(tmp_path)


def test_citbench_operator_paths_are_explicit(tmp_path, monkeypatch):
    source = tmp_path / 'sources'
    dataset = tmp_path / 'dataset'
    monkeypatch.setenv('TABLEFLOW_BENCH_CITBENCH_ROOT', str(source))
    monkeypatch.setenv('TABLEFLOW_BENCH_CITBENCH_DATA_ROOT', str(dataset))
    assert citbench_cli.default_data_root() == source
    assert citbench_pilot_cli.default_source_root() == source
    assert citbench_pilot_cli.default_dataset_root() == dataset


@pytest.mark.parametrize('module', [sheetcopilot_cli, citbench_pilot_cli])
def test_benchmark_cli_accepts_operator_model_ids(module):
    args = module._parser().parse_args([
        'plan', '--run-id', 'example', '--backend', 'our', '--model', 'provider/new-model', '--limit', '1'])
    assert args.model == ['provider/new-model']
