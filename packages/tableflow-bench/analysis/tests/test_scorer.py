import json

from tableflow_bench.analysis.preflight import stratified_t2r
from tableflow_bench.analysis import common
from tableflow_bench.analysis.runner import _task_folder, _task_id
from tableflow_bench.analysis.scorer import exact_match, score_dabench, score_t2rbench


def test_stratified_t2r_is_stable_and_balanced():
    rows = [{"language": lang, "index": i} for lang in ("zh", "en") for i in range(80)]
    first = stratified_t2r(rows, 100, 7)
    second = stratified_t2r(rows, 100, 7)
    assert first == second
    assert sum(row["language"] == "zh" for row in first) == 50
    assert sum(row["language"] == "en" for row in first) == 50


def test_numeric_exact_match_ignores_formatting():
    assert exact_match("answer: 1,000.00", "1000")
    assert exact_match("The answer is 1000 based on 715 rows.", "1000")
    assert not exact_match("answer: 1001", "1000")


def test_dabench_common_answers_label():
    label = {"common_answers": [["mean_fare", "34.65"]]}
    assert score_dabench('{"answer":"34.65"}', label)["exact_match"] == 1


def test_t2r_reference_keypoint_proxy_scores_all_components():
    scored = score_t2rbench("The result is 42 and therefore improves.", {"reference_key_points": "Key Point 1: The result is 42 and improves."})
    assert scored["nac"] == 1
    assert 0 < scored["icc"] <= 1
    assert 0 < scored["gec"] <= 1


def test_t2r_directory_input_is_expanded(tmp_path):
    source = tmp_path / "TeleTableBench" / "data" / "English" / "domain" / "table"
    source.mkdir(parents=True)
    (source / "part.csv").write_text("x\n1\n", encoding="utf-8")
    task = {"index": 3, "file_path": "./domain/table"}
    output = _task_folder(tmp_path, task, tmp_path / "work")
    assert (output / "part.csv").read_text(encoding="utf-8") == "x\n1\n"


def test_headless_cli_strips_embedded_nul(monkeypatch):
    seen = {}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Result()

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    common.run_headless_cli(["fake-cli", "-p"], "left\x00right", env={})
    assert seen["argv"][-1] == "leftright"


def test_t2r_task_ids_are_language_scoped():
    assert _task_id({"language": "zh", "index": 0}, "t2rbench") == "zh-0"
    assert _task_id({"language": "en", "index": 0}, "t2rbench") == "en-0"


def test_proxy_usage_expands_cached_input_tokens(tmp_path):
    usage_path = tmp_path / "proxy_usage.jsonl"
    usage_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "task_id": "task-1",
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 14,
                    "total_tokens": 21,
                    "input_tokens_details": {"cached_tokens": 64},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rows = [{"task_id": "task-1", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}]

    summary = common.apply_proxy_usage(rows, usage_path, "claude-sonnet-5")

    assert rows[0]["input_tokens"] == 7
    assert rows[0]["cache_read_input_tokens"] == 64
    assert rows[0]["output_tokens"] == 14
    assert summary["proxy_matched_request_count"] == 1
    assert summary["cache_read_input_tokens"] == 64
