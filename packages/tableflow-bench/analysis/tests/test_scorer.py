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


def test_stratified_t2r_uses_release_proportions_for_300_tasks():
    rows = [
        *({"language": "zh", "index": index} for index in range(261)),
        *({"language": "en", "index": index} for index in range(125)),
    ]

    sample = stratified_t2r(rows, 300, 20260813)

    assert len(sample) == 300
    assert sum(row["language"] == "zh" for row in sample) == 203
    assert sum(row["language"] == "en" for row in sample) == 97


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


def test_runner_does_not_fuzzy_match_unrelated_files(tmp_path):
    english = tmp_path / "TeleTableBench" / "data" / "English"
    (english / "unrelated").mkdir(parents=True)
    (english / "unrelated" / "train.csv").write_text("x\n1\n", encoding="utf-8")

    output = _task_folder(
        tmp_path,
        {"language": "en", "index": 4, "file_path": "./missing/table", "question": "analyze training"},
        tmp_path / "work",
    )

    assert output.name == "en-4"
    assert list(output.iterdir()) == []


def test_runner_stages_all_files_and_namespaces_language(tmp_path):
    source = tmp_path / "TeleTableBench" / "data" / "English" / "domain" / "table"
    source.mkdir(parents=True)
    for index in range(9):
        (source / f"part_{index}.csv").write_text(f"x\n{index}\n", encoding="utf-8")

    output = _task_folder(
        tmp_path,
        {"language": "en", "index": 8, "file_path": "./domain/table"},
        tmp_path / "work",
    )

    assert output.name == "en-8"
    assert len(list(output.glob("*.csv"))) == 9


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


def test_comparable_cost_uses_one_rate_card_and_preserves_gateway_cost():
    usage = {
        "input_tokens": 10,
        "prompt_tokens": 10,
        "output_tokens": 5,
        "completion_tokens": 5,
        "cache_read_input_tokens": 4,
        "total_cost_usd": 99.0,
    }

    metrics = common.usage_metrics(usage, "gpt-5.6-terra")

    assert metrics["input_tokens"] == 10
    assert metrics["output_tokens"] == 5
    assert metrics["cache_read_input_tokens"] == 4
    assert metrics["cost_usd"] == (10 * 2 + 5 * 12 + 4 * 0.2) / 1_000_000
    assert metrics["gateway_cost_usd"] == 99.0


def test_api_failures_do_not_count_as_a_valid_trial(tmp_path, monkeypatch):
    responses = iter(
        [
            {"failure_type": "api_timeout", "accuracy": 0},
            {"failure_type": "api_rate_limit", "accuracy": 0},
            {"failure_type": "tool_error", "accuracy": 0},
        ]
    )
    monkeypatch.setattr(common.time, "sleep", lambda _: None)

    result = common.run_valid_trial(
        lambda: next(responses),
        metadata={"task_id": "task-1", "trial_index": 1},
        attempts_path=tmp_path / "attempts.jsonl",
        results_path=tmp_path / "results.jsonl",
    )

    attempts = common.load_jsonl(tmp_path / "attempts.jsonl")
    results = common.load_jsonl(tmp_path / "results.jsonl")
    assert result["attempt_index"] == 3
    assert result["failure_type"] == "tool_error"
    assert [row["api_failure"] for row in attempts] == [True, True, False]
    assert len(results) == 1
    assert results[0]["valid_trial"] is True


def test_resume_selects_exactly_one_result_per_task_and_trial(tmp_path):
    results_path = tmp_path / "results.jsonl"
    common.write_jsonl(
        results_path,
        [
            {"task_id": "a", "trial_index": 1, "score": 0.2},
            {"task_id": "a", "trial_index": 1, "score": 0.9},
            {"task_id": "a", "trial_index": 2, "failure_type": "api_timeout"},
            {"task_id": "b", "trial_index": 1, "score": 0.5},
        ],
    )

    rows, completed = common.load_trial_results(results_path, {"a"}, 3)

    assert len(rows) == 1
    assert rows[0]["score"] == 0.2
    assert completed == {("a", 1)}


def test_trial_aggregates_report_mean_min_max_and_range():
    rows = [
        {"trial_index": 1, "score": 0.2},
        {"trial_index": 2, "score": 0.8},
        {"trial_index": 3, "score": 0.5},
    ]

    rounds, spread = common.trial_aggregates(
        rows,
        3,
        lambda trial_rows: {"score": trial_rows[0]["score"]},
        ("score",),
    )

    assert [row["score"] for row in rounds] == [0.2, 0.8, 0.5]
    assert spread == {
        "score_trial_mean": 0.5,
        "score_trial_min": 0.2,
        "score_trial_max": 0.8,
        "score_trial_range": 0.6000000000000001,
    }
